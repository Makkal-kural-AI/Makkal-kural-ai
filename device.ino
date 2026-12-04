/*
  Makkal Kural AI - ESP32 voice unit

  Press the button -> speak for 5 seconds -> the audio is streamed to the device API
  (api.py on Render) -> the complaint is transcribed, classified and saved to Supabase
  -> the OLED shows the tracking ID and a spoken confirmation plays.

  BOARD:  Tools > Board > esp32 > "ESP32 Dev Module"   (NOT Arduino Uno)
  LIBRARY: U8g2 (Library Manager). Nothing else to install.
  FILE:   copy secrets.h.example to secrets.h and fill it in.

  WIRING (GPIO numbers)
    Button            GPIO 4  -> GND            (internal pull-up used)
    INMP441 mic       SCK 14, WS 15, SD 32, L/R -> GND, VDD 3.3V
    MAX98357A amp     BCLK 26, LRC 25, DIN 27   (DIN moved from 22: GPIO 22 is the OLED SCL)
    OLED (I2C)        SDA 21, SCL 22
*/

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <Wire.h>
#include <U8g2lib.h>
#include <driver/i2s.h>
#include "secrets.h"

#ifndef DEVICE_LOCATION
#define DEVICE_LOCATION ""
#endif
#ifndef DEVICE_LAT
#define DEVICE_LAT 0.0
#endif
#ifndef DEVICE_LON
#define DEVICE_LON 0.0
#endif

// ---------------- Settings ----------------
#define BUTTON_PIN      4
#define I2S_MIC_SCK     14
#define I2S_MIC_WS      15
#define I2S_MIC_SD      32
#define I2S_AMP_BCLK    26
#define I2S_AMP_LRC     25
#define I2S_AMP_DIN     27

#define MIC_PORT        I2S_NUM_0
#define AMP_PORT        I2S_NUM_1
#define SAMPLE_RATE     16000
#define RECORD_SECONDS  5
#define MIC_GAIN_SHIFT  14      // lower = louder (13 doubles the volume, 15 halves it)
#define SPEAKER_VOLUME  100     // percent. The server already sets every clip to a clean, loud level (85% peak),
                                // so 100 = full clean volume. Above 100 can clip; below 100 is quieter.

// Spoken clips are downloaded into RAM first, then played, so Wi-Fi hiccups cannot interrupt the sound.
#define CLIP_BLOCK       4096   // bytes per RAM block
#define CLIP_MAX_BLOCKS  40     // up to 160 KB (about 5 s of 16 kHz speech)
#define HEAP_RESERVE     45000  // always keep this much free heap for the TLS connection

const uint16_t SERVER_PORT        = 443;
const uint32_t WAKE_TIMEOUT_MS    = 75000;   // Render free plans sleep; waking can take ~1 minute
const uint32_t PROCESS_TIMEOUT_MS = 120000;  // speech recognition time on the server
const uint32_t SERVER_FRESH_MS    = 600000;  // skip the wake-up check if the server answered <10 min ago

U8G2_SSD1306_128X64_NONAME_F_HW_I2C u8g2(U8G2_R0, /* reset=*/ U8X8_PIN_NONE);

uint32_t serverOkAt = 0;
bool     serverEverOk = false;

// ---------------- OLED ----------------
void showLines(const char* l1, const char* l2 = "", const char* l3 = "") {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_6x10_tr);
  u8g2.drawStr(0, 14, l1);
  u8g2.drawStr(0, 34, l2);
  u8g2.drawStr(0, 54, l3);
  u8g2.sendBuffer();
}

void showReady() {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_ncenB08_tr);
  u8g2.drawStr(12, 14, "MAKKAL KURAL AI");
  u8g2.setFont(u8g2_font_ncenB10_tr);
  u8g2.drawStr(10, 38, "Press to Speak");
  u8g2.setFont(u8g2_font_6x10_tr);
  u8g2.drawStr(5, 58, "Your Voice - Priority");
  u8g2.sendBuffer();
}

// ---------------- Wi-Fi ----------------
bool ensureWifi() {
  if (WiFi.status() == WL_CONNECTED) return true;
  showLines("Connecting WiFi...");
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 20000) delay(250);
  if (WiFi.status() != WL_CONNECTED) {
    showLines("WiFi failed!", "Check secrets.h", "or the router");
    return false;
  }
  WiFi.setSleep(false);   // modem sleep causes periodic current spikes (audible crackle) and delay jitter
  return true;
}

// ---------------- I2S ----------------
void setupMic() {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  cfg.sample_rate = SAMPLE_RATE;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT;          // INMP441 sends 24 bits in a 32-bit slot
  cfg.channel_format = I2S_CHANNEL_FMT_ONLY_LEFT;           // L/R pin tied to GND = left
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count = 16;                                    // ~250 ms of buffer while Wi-Fi sends
  cfg.dma_buf_len = 256;
  cfg.use_apll = false;

  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = I2S_MIC_SCK;
  pins.ws_io_num = I2S_MIC_WS;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num = I2S_MIC_SD;

  i2s_driver_install(MIC_PORT, &cfg, 0, NULL);
  i2s_set_pin(MIC_PORT, &pins);
}

void setupAmp() {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX);
  cfg.sample_rate = SAMPLE_RATE;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  cfg.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count = 10;                                    // 10 x 512 frames = about 0.3 s of audio queued
  cfg.dma_buf_len = 512;
  cfg.use_apll = false;
  cfg.tx_desc_auto_clear = true;                             // silence (not noise) if the buffer ever runs dry

  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = I2S_AMP_BCLK;
  pins.ws_io_num = I2S_AMP_LRC;
  pins.data_out_num = I2S_AMP_DIN;
  pins.data_in_num = I2S_PIN_NO_CHANGE;

  i2s_driver_install(AMP_PORT, &cfg, 0, NULL);
  i2s_set_pin(AMP_PORT, &pins);
  i2s_zero_dma_buffer(AMP_PORT);
}

// ---------------- Tiny HTTP helpers ----------------
// Reads one text line (without CR/LF). Returns false on timeout / closed connection.
bool readLine(WiFiClientSecure &c, String &out, uint32_t deadline) {
  out = "";
  while ((int32_t)(deadline - millis()) > 0) {
    while (c.available()) {
      char ch = (char)c.read();
      if (ch == '\n') return true;
      if (ch != '\r' && out.length() < 512) out += ch;
    }
    if (!c.connected() && !c.available()) return false;
    delay(2);
  }
  return false;
}

struct HttpReply {
  int  status = 0;
  long contentLength = -1;
  bool chunked = false;
};

// Reads the status line and headers. Leaves the body unread.
bool readHeaders(WiFiClientSecure &c, HttpReply &r, uint32_t deadline) {
  String line;
  if (!readLine(c, line, deadline) || !line.startsWith("HTTP/")) return false;
  r.status = line.substring(9, 12).toInt();
  while (true) {
    if (!readLine(c, line, deadline)) return false;
    if (line.length() == 0) return true;              // blank line = end of headers
    line.toLowerCase();
    if (line.startsWith("content-length:")) r.contentLength = line.substring(15).toInt();
    if (line.startsWith("transfer-encoding:") && line.indexOf("chunked") >= 0) r.chunked = true;
  }
}

// Reads the body piece by piece, handling both Content-Length and chunked replies.
struct BodyReader {
  WiFiClientSecure *c;
  HttpReply *r;
  long remaining;
  bool done;
  BodyReader(WiFiClientSecure *client, HttpReply *reply)
    : c(client), r(reply), remaining(reply->chunked ? 0 : reply->contentLength), done(false) {}

  // Returns bytes read (>0), 0 when the body is finished, -1 on timeout.
  int read(uint8_t *buf, size_t n, uint32_t deadline) {
    if (done) return 0;
    if (r->chunked) {
      if (remaining == 0) {
        String line;
        if (!readLine(*c, line, deadline)) { done = true; return 0; }
        if (line.length() == 0 && !readLine(*c, line, deadline)) { done = true; return 0; }
        remaining = strtol(line.c_str(), NULL, 16);
        if (remaining <= 0) { done = true; return 0; }
      }
    } else if (r->contentLength >= 0 && remaining <= 0) {
      done = true; return 0;
    }
    if (remaining > 0 && n > (size_t)remaining) n = (size_t)remaining;
    while ((int32_t)(deadline - millis()) > 0) {
      int avail = c->available();
      if (avail > 0) {
        int got = c->read(buf, n < (size_t)avail ? n : (size_t)avail);
        if (got > 0) { if (remaining > 0) remaining -= got; return got; }
      }
      if (!c->connected() && !c->available()) { done = true; return 0; }
      delay(2);
    }
    return -1;
  }
};

// Pulls "value" out of a compact JSON string such as {"ok":true,"tracking_id":"MKAI-123456"}
String jsonField(const String &json, const char *key) {
  String needle = String("\"") + key + "\":";
  int i = json.indexOf(needle);
  if (i < 0) return "";
  i += needle.length();
  if (i < (int)json.length() && json[i] == '"') {
    int end = json.indexOf('"', i + 1);
    return end < 0 ? String("") : json.substring(i + 1, end);
  }
  int end = i;
  while (end < (int)json.length() && json[end] != ',' && json[end] != '}') end++;
  return json.substring(i, end);
}

String readSmallBody(WiFiClientSecure &c, HttpReply &r, uint32_t deadline) {
  String body;
  uint8_t buf[128];
  BodyReader reader(&c, &r);
  while (body.length() < 1024) {
    int n = reader.read(buf, sizeof(buf), deadline);
    if (n <= 0) break;
    for (int i = 0; i < n; i++) body += (char)buf[i];
  }
  return body;
}

// ---------------- Wake the server (Render free plans sleep) ----------------
bool wakeServer() {
  if (serverEverOk && millis() - serverOkAt < SERVER_FRESH_MS) return true;
  if (!ensureWifi()) return false;
  showLines("Waking server...", "(up to 1 minute)");
  WiFiClientSecure client;
  client.setInsecure();
  uint32_t deadline = millis() + WAKE_TIMEOUT_MS;
  if (!client.connect(SERVER_HOST, SERVER_PORT)) return false;
  client.print(String("GET /health HTTP/1.1\r\nHost: ") + SERVER_HOST + "\r\nConnection: close\r\n\r\n");
  HttpReply reply;
  if (!readHeaders(client, reply, deadline)) return false;
  client.stop();
  if (reply.status != 200) return false;
  serverEverOk = true;
  serverOkAt = millis();
  return true;
}

// ---------------- Record + upload ----------------
enum UploadResult { UP_OK, UP_NO_SPEECH, UP_BAD_KEY, UP_SERVER_ERROR, UP_NET_ERROR };

void putLE32(uint8_t *p, uint32_t v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }
void putLE16(uint8_t *p, uint16_t v) { p[0] = v; p[1] = v >> 8; }

void buildWavHeader(uint8_t *h, uint32_t dataBytes) {
  memcpy(h, "RIFF", 4);          putLE32(h + 4, 36 + dataBytes);
  memcpy(h + 8, "WAVEfmt ", 8);  putLE32(h + 16, 16);
  putLE16(h + 20, 1);            putLE16(h + 22, 1);                       // PCM, mono
  putLE32(h + 24, SAMPLE_RATE);  putLE32(h + 28, SAMPLE_RATE * 2);
  putLE16(h + 32, 2);            putLE16(h + 34, 16);
  memcpy(h + 36, "data", 4);     putLE32(h + 40, dataBytes);
}

UploadResult recordAndUpload(String &trackingId, String &category, String &language) {
  if (!ensureWifi()) return UP_NET_ERROR;

  WiFiClientSecure client;
  client.setInsecure();   // see README: pin Render's certificate for production use
  showLines("Connecting...");
  if (!client.connect(SERVER_HOST, SERVER_PORT)) return UP_NET_ERROR;

  const uint32_t totalSamples = (uint32_t)SAMPLE_RATE * RECORD_SECONDS;
  const uint32_t dataBytes = totalSamples * 2;

  String head = String("POST /upload_audio HTTP/1.1\r\nHost: ") + SERVER_HOST +
                "\r\nX-Device-Key: " + DEVICE_API_KEY +
                "\r\nContent-Type: audio/wav\r\nContent-Length: " + String(44 + dataBytes) +
                "\r\nConnection: close\r\n";
  if (strlen(DEVICE_LOCATION) > 0) head += String("X-Location: ") + DEVICE_LOCATION + "\r\n";
  if (DEVICE_LAT != 0.0 || DEVICE_LON != 0.0) {
    head += String("X-Latitude: ") + String((double)DEVICE_LAT, 6) + "\r\n";
    head += String("X-Longitude: ") + String((double)DEVICE_LON, 6) + "\r\n";
  }
  head += "\r\n";
  client.print(head);

  uint8_t wavHeader[44];
  buildWavHeader(wavHeader, dataBytes);
  if (client.write(wavHeader, sizeof(wavHeader)) != sizeof(wavHeader)) return UP_NET_ERROR;

  showLines("Listening...", "Speak now / Pesungal");
  i2s_zero_dma_buffer(MIC_PORT);

  int32_t raw[256];
  int16_t pcm[256];
  int32_t dc = 0;
  uint32_t sent = 0;
  int lastSecondShown = -1;
  while (sent < totalSamples) {
    size_t bytesRead = 0;
    i2s_read(MIC_PORT, raw, sizeof(raw), &bytesRead, 1000 / portTICK_PERIOD_MS);
    uint32_t n = bytesRead / 4;
    if (n == 0) continue;
    if (n > totalSamples - sent) n = totalSamples - sent;
    for (uint32_t i = 0; i < n; i++) {
      int32_t s = raw[i] >> MIC_GAIN_SHIFT;
      dc += (s - dc) / 128;                       // remove the microphone's DC offset
      s -= dc;
      if (s > 32767) s = 32767;
      if (s < -32768) s = -32768;
      pcm[i] = (int16_t)s;
    }
    if (client.write((uint8_t *)pcm, n * 2) != n * 2) return UP_NET_ERROR;
    sent += n;

    int left = RECORD_SECONDS - (int)(sent / SAMPLE_RATE);
    if (left != lastSecondShown) {
      lastSecondShown = left;
      char buf[24];
      snprintf(buf, sizeof(buf), "%d s left", left);
      showLines("Listening...", buf);
    }
  }

  showLines("Processing AI...", "Please wait");
  uint32_t deadline = millis() + PROCESS_TIMEOUT_MS;
  HttpReply reply;
  if (!readHeaders(client, reply, deadline)) return UP_NET_ERROR;
  String body = readSmallBody(client, reply, deadline);
  client.stop();
  Serial.printf("Server replied %d: %s\n", reply.status, body.c_str());

  if (reply.status == 200) {
    trackingId = jsonField(body, "tracking_id");
    category = jsonField(body, "category");
    language = jsonField(body, "language");
    return trackingId.length() > 0 ? UP_OK : UP_SERVER_ERROR;
  }
  if (reply.status == 422) return UP_NO_SPEECH;
  if (reply.status == 401 || reply.status == 503) return UP_BAD_KEY;
  return UP_SERVER_ERROR;
}

// ---------------- Spoken messages ----------------
// Converts 16-bit mono PCM from the server to the stereo the amplifier expects, applies the
// volume with a hard clamp (no wrap-around distortion) and carries an odd byte between chunks.
struct PcmPlayer {
  uint8_t carry = 0;
  bool haveCarry = false;
  int16_t out[512 * 2];

  void flush(size_t samples) {
    size_t written = 0;
    i2s_write(AMP_PORT, out, samples * 4, &written, portMAX_DELAY);
  }

  void feed(const uint8_t *data, size_t len) {
    size_t n = 0;
    for (size_t i = 0; i < len; i++) {
      if (!haveCarry) { carry = data[i]; haveCarry = true; continue; }
      int32_t s = (int16_t)(carry | (data[i] << 8));
      haveCarry = false;
      s = s * SPEAKER_VOLUME / 100;
      if (s > 32767) s = 32767;
      if (s < -32768) s = -32768;
      out[2 * n] = out[2 * n + 1] = (int16_t)s;
      if (++n == 512) { flush(n); n = 0; }
    }
    if (n) flush(n);
  }

  // Push silence through so everything still queued in the DMA buffer is played to the end
  // (zeroing the buffer straight away would chop the last 0.3 s and click).
  void drain() {
    memset(out, 0, sizeof(out));
    for (int i = 0; i < 12; i++) flush(512);
  }
};

bool playClip(const String &path) {
  WiFiClientSecure client;
  client.setInsecure();
  if (!client.connect(SERVER_HOST, SERVER_PORT)) return false;
  client.print(String("GET ") + path + " HTTP/1.1\r\nHost: " + SERVER_HOST +
               "\r\nX-Device-Key: " + DEVICE_API_KEY + "\r\nConnection: close\r\n\r\n");

  uint32_t deadline = millis() + 40000;               // the first speech generation can take a few seconds
  HttpReply reply;
  if (!readHeaders(client, reply, deadline) || reply.status != 200) { client.stop(); return false; }

  BodyReader reader(&client, &reply);
  uint8_t header[44];
  size_t have = 0;
  while (have < sizeof(header)) {                       // the server sends a plain 44-byte WAV header
    int n = reader.read(header + have, sizeof(header) - have, deadline);
    if (n <= 0) { client.stop(); return false; }
    have += n;
  }
  if (memcmp(header, "RIFF", 4) != 0 || memcmp(header + 36, "data", 4) != 0) { client.stop(); return false; }
  uint32_t rate = header[24] | (header[25] << 8) | (header[26] << 16) | ((uint32_t)header[27] << 24);
  if (rate < 8000 || rate > 48000) rate = SAMPLE_RATE;

  // 1) Download the clip into RAM (in small blocks so heap fragmentation cannot block it).
  static uint8_t *blocks[CLIP_MAX_BLOCKS];
  static uint16_t lens[CLIP_MAX_BLOCKS];
  size_t count = 0;
  bool finished = false;
  while (!finished && count < CLIP_MAX_BLOCKS && ESP.getMaxAllocHeap() > (size_t)CLIP_BLOCK + HEAP_RESERVE) {
    uint8_t *b = (uint8_t *)malloc(CLIP_BLOCK);
    if (!b) break;
    size_t got = 0;
    while (got < CLIP_BLOCK) {
      int n = reader.read(b + got, CLIP_BLOCK - got, deadline);
      if (n <= 0) { finished = true; break; }
      got += n;
    }
    if (got == 0) { free(b); break; }
    blocks[count] = b;
    lens[count] = (uint16_t)got;
    count++;
  }

  // 2) Play it from RAM: no network delay can cause gaps now.
  if (rate != SAMPLE_RATE) i2s_set_sample_rates(AMP_PORT, rate);
  PcmPlayer player;
  for (size_t i = 0; i < count; i++) {
    player.feed(blocks[i], lens[i]);
    free(blocks[i]);
  }
  // 3) A clip bigger than the RAM buffer: stream the remainder.
  if (!finished) {
    uint8_t buf[1024];
    int n;
    while ((n = reader.read(buf, sizeof(buf), deadline)) > 0) player.feed(buf, n);
  }
  client.stop();
  player.drain();
  i2s_zero_dma_buffer(AMP_PORT);
  if (rate != SAMPLE_RATE) i2s_set_sample_rates(AMP_PORT, SAMPLE_RATE);
  return count > 0;
}

// Spoken confirmation first, then the tracking ID read out slowly and clearly.
void speakResult(const String &language, const String &trackingId) {
  String lang = language.startsWith("ta") ? "ta" : "en";
  playClip(String("/confirmation.wav?lang=") + lang);
  if (trackingId.length() > 0) {
    playClip(String("/tracking_id.wav?lang=") + lang + "&id=" + trackingId);
  }
}

// ---------------- One button press ----------------
void handleComplaint() {
  if (!wakeServer()) {
    serverEverOk = false;
    showLines("Server not reachable", "Check Wi-Fi / Render", "and try again");
    delay(3500);
    showReady();
    return;
  }

  String trackingId, category, language;
  UploadResult result = recordAndUpload(trackingId, category, language);

  switch (result) {
    case UP_OK: {
      serverOkAt = millis();
      u8g2.clearBuffer();
      u8g2.setFont(u8g2_font_6x10_tr);
      u8g2.drawStr(0, 12, "Complaint saved!");
      u8g2.drawStr(0, 30, "Your tracking ID:");
      u8g2.setFont(u8g2_font_ncenB10_tr);
      u8g2.drawStr(0, 48, trackingId.c_str());
      u8g2.setFont(u8g2_font_6x10_tr);
      u8g2.drawStr(0, 62, category.substring(0, 21).c_str());
      u8g2.sendBuffer();
      speakResult(language, trackingId);
      delay(4000);
      break;
    }
    case UP_NO_SPEECH:
      showLines("Could not hear you", "Move closer and", "press to try again");
      delay(3500);
      break;
    case UP_BAD_KEY:
      showLines("Device not allowed", "Check DEVICE_API_KEY", "on ESP32 and Render");
      delay(4500);
      break;
    case UP_SERVER_ERROR:
      showLines("Server error", "Try again in a", "few seconds");
      delay(3500);
      break;
    default:
      serverEverOk = false;
      showLines("Network error", "Upload failed", "Try again");
      delay(3500);
      break;
  }
  showReady();
}

// ---------------- Arduino entry points ----------------
void setup() {
  Serial.begin(115200);
  delay(500);
  pinMode(BUTTON_PIN, INPUT_PULLUP);

  Wire.begin(21, 22);
  Wire.setClock(400000);
  u8g2.begin();

  setupMic();
  setupAmp();

  if (ensureWifi()) {
    Serial.printf("WiFi connected, IP %s\n", WiFi.localIP().toString().c_str());
    wakeServer();                      // warms up Render so the first complaint is fast
  }
  showReady();
}

void loop() {
  if (digitalRead(BUTTON_PIN) == LOW) {
    delay(40);                          // debounce
    if (digitalRead(BUTTON_PIN) == LOW) {
      handleComplaint();
      while (digitalRead(BUTTON_PIN) == LOW) delay(10);   // wait for release
    }
  }
  delay(10);
}
