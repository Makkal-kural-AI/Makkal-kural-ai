/*
 * Makkal Kural AI - ESP32 voice complaint device (v2)
 *
 * Board : "ESP32 Dev Module"          Libs: U8g2 (olikraus)
 * Files : this .ino + tamil_text.h + secrets.h  (all in the SAME folder)
 *
 * GPIO map (unchanged):
 *   INMP441 mic : WS=15  SCK=14  SD=32  L/R=GND  VDD=3.3V  GND=GND
 *   MAX98357A   : BCLK=26  LRC=25  DIN=27  VIN=5V  GND=GND  (SD, GAIN: unconnected)
 *   OLED SSD1306: SDA=21  SCL=22
 *   Button      : GPIO4 -> GND (internal pull-up)
 *
 * One complaint:
 *   press button -> Tamil spoken "please speak" -> record (any length, pauses are
 *   fine) -> ends after SILENCE_END_MS of silence, or press the button again ->
 *   audio is streamed to the server while you speak -> server transcribes,
 *   classifies, saves -> spoken confirmation with the tracking ID in the language
 *   you spoke -> ID stays on the OLED until the next button press.
 */

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <U8g2lib.h>
#include <driver/i2s.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <freertos/stream_buffer.h>
#include <math.h>
#include "secrets.h"      // WIFI_SSID, WIFI_PASSWORD, DEVICE_TOKEN
#include "tamil_text.h"   // Tamil phrases as bitmaps (generated)

// Declared above every function that uses it (Arduino auto-prototype rule).
struct Body {
  bool chunked = false;
  long remaining = -1;   // -1 = unknown (read until the server closes)
  bool done = false;
};
struct Reply {
  int status = 0;
  String id, category, lang, message;
  bool audio = false;
};

// ======================= SETTINGS YOU MAY CHANGE =======================
#define SERVER_HOST        "makkal-kural-api.onrender.com"  // exact address, no https://
#define SERVER_PORT        443
#define DEVICE_LOCATION    "Village Office"                 // ASCII only
#define PLAY_WELCOME       1        // 1 = speak welcome message at power-on

// Recording / pause detection
#define SILENCE_END_MS     10000    // this long without speech ends the complaint
#define NO_SPEECH_MS       15000    // nobody spoke after the prompt -> cancel
#define MAX_RECORD_MS      300000   // safety limit (5 min); sent normally, never discarded
#define MIN_STOP_PRESS_MS  1500     // ignore the button this long after recording starts

// Microphone (INMP441 sends 24-bit in a 32-bit slot)
#define MIC_RIGHT          0        // 0 = mic L/R pin on GND, 1 = L/R pin on 3V3
#define MIC_SHIFT          11       // lower = more raw gain (try 10 or 12)
#define TARGET_RMS         2500.0f  // level the automatic gain aims for (speech)
#define MAX_GAIN           20.0f    // automatic gain limit
#define SPEECH_RATIO       3.0f     // speech = this many times above the noise floor
#define SPEECH_ABS         15.0f    // ...plus this much (stops tiny noise triggering)

// Speaker
#define PLAY_GAIN_PCT      100      // 100 = as sent by server (already normalised); up to 160
// =======================================================================

#define BUTTON_PIN    4
#define SAMPLE_RATE   16000
#define I2S_MIC_WS    15
#define I2S_MIC_SD    32
#define I2S_MIC_SCK   14
#define I2S_AMP_BCLK  26
#define I2S_AMP_LRC   25
#define I2S_AMP_DIN   27

static const i2s_port_t MIC_PORT = I2S_NUM_0;
static const i2s_port_t AMP_PORT = I2S_NUM_1;

#define BLOCK         256            // samples per processing block (16 ms)
#define PRE_BLOCKS    30             // 480 ms kept from before speech was detected
#define HANG_BLOCKS   44             // 700 ms of audio kept after speech stops
#define HP_R          0.97f          // ~75 Hz high-pass (removes rumble / DC)
#define STREAM_BYTES  49152          // 1.5 s buffer between recorder and uploader

U8g2_SSD1306_128X64_NONAME_F_HW_I2C u8g2(U8G2_R0, U8X8_PIN_NONE);

uint32_t lastServerWake = 0;

// ---------------------------------------------------------------- display
void drawCentered(const char *s, int baseline) {
  int w = u8g2.getStrWidth(s);
  u8g2.drawStr((128 - w) / 2, baseline, s);
}
void drawTamil(const unsigned char *bmp, int w, int y) {
  u8g2.drawXBMP((128 - w) / 2, y, w, T_HEIGHT, (const uint8_t *)bmp);
}
#define TAMIL(name) name, name##_W

// English on top, Tamil below, optional small English line at the bottom.
void screen(const char *en, const unsigned char *ta, int taW, const char *extra = "") {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_7x13B_tr);
  drawCentered(en, 13);
  drawTamil(ta, taW, 19);
  u8g2.setFont(u8g2_font_6x10_tr);
  drawCentered(extra, 54);
  u8g2.sendBuffer();
}

void showHome() {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_7x13B_tr);
  drawCentered("MAKKAL KURAL AI", 11);
  drawTamil(TAMIL(T_BRAND), 14);
  u8g2.setFont(u8g2_font_6x10_tr);
  drawCentered("READY TO REGISTER", 42);
  drawTamil(TAMIL(T_READY), 47);
  u8g2.sendBuffer();
}

void showRegistered(const char *id) {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_7x13B_tr);
  drawCentered("REGISTERED!", 12);
  drawTamil(TAMIL(T_REGISTERED), 15);
  char line[32];
  snprintf(line, sizeof(line), "ID: %s", id);
  drawCentered(line, 44);
  drawTamil(TAMIL(T_PRESS), 49);
  u8g2.sendBuffer();
}

// ---------------------------------------------------------------- I2S
void setupMic() {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  cfg.sample_rate = SAMPLE_RATE;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT;
#if MIC_RIGHT
  cfg.channel_format = I2S_CHANNEL_FMT_ONLY_RIGHT;
#else
  cfg.channel_format = I2S_CHANNEL_FMT_ONLY_LEFT;
#endif
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count = 16;
  cfg.dma_buf_len = 256;
  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = I2S_MIC_SCK;
  pins.ws_io_num = I2S_MIC_WS;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num = I2S_MIC_SD;
  esp_err_t a = i2s_driver_install(MIC_PORT, &cfg, 0, NULL);
  esp_err_t b = i2s_set_pin(MIC_PORT, &pins);
  Serial.printf("Mic I2S: install=%s set_pin=%s\n", esp_err_to_name(a), esp_err_to_name(b));
}

void setupAmp() {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX);
  cfg.sample_rate = SAMPLE_RATE;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  cfg.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;      // each sample sent twice (L+R)
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count = 8;
  cfg.dma_buf_len = 256;
  cfg.tx_desc_auto_clear = true;
  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = I2S_AMP_BCLK;
  pins.ws_io_num = I2S_AMP_LRC;
  pins.data_out_num = I2S_AMP_DIN;
  pins.data_in_num = I2S_PIN_NO_CHANGE;
  esp_err_t a = i2s_driver_install(AMP_PORT, &cfg, 0, NULL);
  esp_err_t b = i2s_set_pin(AMP_PORT, &pins);
  Serial.printf("Amp I2S: install=%s set_pin=%s\n", esp_err_to_name(a), esp_err_to_name(b));
}

// ---------------------------------------------------------------- recorder task
// Runs on its own so slow network writes never make the microphone lose samples.
// Per 16 ms block: high-pass -> level -> adaptive noise floor -> speech decision ->
// automatic gain -> audio goes to the stream buffer only while someone is speaking
// (plus 480 ms before and 700 ms after), so long silences are not uploaded.
StreamBufferHandle_t sb;
volatile bool recActive = false, recDone = false, recStop = false, speechSeen = false;
volatile int endReason = 0;        // 1 silence, 2 nobody spoke, 3 button, 4 max time
volatile uint32_t dropped = 0, clipped = 0, speechBlocks = 0;
volatile float dbgGain = 1, dbgFloor = 0;
uint32_t recStartMs = 0, lastSpeechMs = 0;
static int16_t preBuf[PRE_BLOCKS][BLOCK];

static void pushBlock(const int16_t *blk) {
  if (xStreamBufferSpacesAvailable(sb) >= BLOCK * 2) xStreamBufferSend(sb, blk, BLOCK * 2, 0);
  else dropped += BLOCK * 2;
}

void recTask(void *) {
  int32_t raw[BLOCK];
  float tmp[BLOCK];
  int16_t pcm[BLOCK];
  float xPrev = 0, yPrev = 0, gain = 1, nf = 0;
  int blocks = 0, speechRun = 0, hang = 0, preCount = 0, preHead = 0;
  bool wasActive = false;

  for (;;) {
    if (!recActive) { wasActive = false; vTaskDelay(pdMS_TO_TICKS(10)); continue; }
    if (!wasActive) {
      wasActive = true;
      xPrev = yPrev = 0; gain = 1; nf = 0;
      blocks = speechRun = hang = preCount = preHead = 0;
    }
    size_t br = 0;
    i2s_read(MIC_PORT, raw, sizeof(raw), &br, pdMS_TO_TICKS(100));
    if (br < sizeof(raw)) continue;

    float sumSq = 0;
    for (int i = 0; i < BLOCK; i++) {
      float s = (float)(raw[i] >> MIC_SHIFT);
      float y = s - xPrev + HP_R * yPrev;
      xPrev = s; yPrev = y;
      tmp[i] = y;
      sumSq += y * y;
    }
    float rms = sqrtf(sumSq / BLOCK);

    // adaptive noise floor (first 0.4 s: measure; afterwards follow slowly, only in non-speech)
    float thr = nf * SPEECH_RATIO + SPEECH_ABS;
    bool isSpeech = (blocks >= 25) && rms > thr;
    if (blocks < 25) nf = (blocks == 0) ? rms : 0.8f * nf + 0.2f * rms;
    else if (!isSpeech) nf = (rms < nf) ? 0.8f * nf + 0.2f * rms : nf + (rms - nf) * 0.003f;
    if (nf < 2) nf = 2;
    blocks++;

    // automatic gain: pull down fast when loud, creep up slowly when quiet
    if (isSpeech) {
      float want = TARGET_RMS / fmaxf(rms, 1.0f);
      gain += (want - gain) * (want < gain ? 0.3f : 0.01f);
      if (gain < 1.0f) gain = 1.0f;
      if (gain > MAX_GAIN) gain = MAX_GAIN;
      speechBlocks++;
    }
    for (int i = 0; i < BLOCK; i++) {
      float v = tmp[i] * gain;
      if (v > 30000) { v = 30000; clipped++; }
      else if (v < -30000) { v = -30000; clipped++; }
      pcm[i] = (int16_t)v;
    }
    dbgGain = gain; dbgFloor = nf;

    uint32_t now = millis();
    speechRun = isSpeech ? speechRun + 1 : 0;
    if (!speechSeen) {
      memcpy(preBuf[preHead], pcm, sizeof(pcm));
      preHead = (preHead + 1) % PRE_BLOCKS;
      if (preCount < PRE_BLOCKS) preCount++;
      if (speechRun >= 3) {                       // 48 ms of speech: start of complaint
        speechSeen = true;
        lastSpeechMs = now;
        hang = HANG_BLOCKS;
        int start = (preHead - preCount + PRE_BLOCKS) % PRE_BLOCKS;
        for (int k = 0; k < preCount; k++) pushBlock(preBuf[(start + k) % PRE_BLOCKS]);
      }
    } else {
      if (isSpeech) { lastSpeechMs = now; hang = HANG_BLOCKS; }
      if (hang > 0) { pushBlock(pcm); if (!isSpeech) hang--; }
    }

    uint32_t elapsed = now - recStartMs;
    int why = 0;
    if (recStop) why = 3;
    else if (speechSeen && (now - lastSpeechMs) > SILENCE_END_MS) why = 1;
    else if (!speechSeen && elapsed > NO_SPEECH_MS) why = 2;
    else if (elapsed > MAX_RECORD_MS) why = 4;
    if (why) { endReason = why; recActive = false; recDone = true; }
  }
}

void startRecording() {
  endReason = 0; recDone = false; recStop = false; speechSeen = false;
  dropped = 0; clipped = 0; speechBlocks = 0;
  xStreamBufferReset(sb);
  recStartMs = millis();
  recActive = true;
}

// ---------------------------------------------------------------- network helpers
void connectWiFi() {
  screen("CONNECTING WIFI", TAMIL(T_WIFI), WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 20000) { delay(250); Serial.print('.'); }
  Serial.println(WiFi.status() == WL_CONNECTED ? "\nWiFi connected" : "\nWiFi failed");
}

// Free Render servers sleep; /health wakes them (can take about a minute).
bool wakeServer() {
  screen("SERVER STARTING", TAMIL(T_SERVERWAIT), "up to 1 minute");
  WiFiClientSecure client;
  client.setInsecure();
  HTTPClient http;
  http.setTimeout(60000);
  if (!http.begin(client, String("https://") + SERVER_HOST + "/health")) return false;
  int code = http.GET();
  http.end();
  Serial.printf("health -> %d\n", code);
  bool awake = (code > 0 && code < 500);      // any real reply means the server is awake
  if (awake) { lastServerWake = millis(); if (lastServerWake == 0) lastServerWake = 1; }
  return awake;
}

String readLine(WiFiClientSecure &c, uint32_t deadline) {
  String s;
  while (millis() < deadline) {
    if (c.available()) {
      char ch = c.read();
      if (ch == '\n') return s;
      if (ch != '\r') s += ch;
    } else if (!c.connected()) break;
    else delay(1);
  }
  return s;
}

String headerValue(const String &line) {
  int i = line.indexOf(':');
  String v = (i < 0) ? "" : line.substring(i + 1);
  v.trim();
  return v;
}

// Reads status line + headers; fills Body (length / chunked) and Reply (X-* headers).
void readResponseHead(WiFiClientSecure &c, Body &body, Reply &r, uint32_t deadline) {
  String st = readLine(c, deadline);
  r.status = st.length() >= 12 ? st.substring(9, 12).toInt() : 0;
  Serial.println(st);
  while (true) {
    String line = readLine(c, deadline);
    if (line.length() == 0) break;
    String low = line; low.toLowerCase();
    if (low.startsWith("content-length:")) body.remaining = headerValue(line).toInt();
    else if (low.startsWith("transfer-encoding:") && low.indexOf("chunked") >= 0) { body.chunked = true; body.remaining = 0; }
    else if (low.startsWith("x-tracking-id:")) r.id = headerValue(line);
    else if (low.startsWith("x-category:"))    r.category = headerValue(line);
    else if (low.startsWith("x-lang:"))        r.lang = headerValue(line);
    else if (low.startsWith("x-message:"))     r.message = headerValue(line);
    else if (low.startsWith("x-audio:"))       r.audio = true;
  }
}

int bodyRead(WiFiClientSecure &c, Body &b, uint8_t *buf, size_t want, uint32_t deadline) {
  if (b.done) return 0;
  if (b.chunked && b.remaining == 0) {
    String line = readLine(c, deadline);
    if (line.length() == 0) line = readLine(c, deadline);
    b.remaining = strtol(line.c_str(), NULL, 16);
    if (b.remaining <= 0) { b.done = true; return 0; }
  }
  if (b.remaining >= 0 && (size_t)b.remaining < want) want = b.remaining;
  if (want == 0) { b.done = true; return 0; }
  while (!c.available()) {
    if (!c.connected() || millis() > deadline) { b.done = true; return 0; }
    delay(1);
  }
  int n = c.read(buf, want);
  if (n <= 0) { b.done = true; return 0; }
  if (b.remaining >= 0) {
    b.remaining -= n;
    if (!b.chunked && b.remaining == 0) b.done = true;
  }
  return n;
}

// Play raw 16-bit mono 16 kHz PCM that arrives over the socket.
void playBody(WiFiClientSecure &c, Body &b, uint32_t deadline) {
  uint8_t in[1024];
  int16_t out[1024];
  int have = 0;
  while (true) {
    int n = bodyRead(c, b, in + have, sizeof(in) - have, deadline);
    if (n <= 0) break;
    have += n;
    int usable = have & ~1;
    int samples = usable / 2;
    for (int i = 0; i < samples; i++) {
      int32_t v = (int16_t)(in[2 * i] | (in[2 * i + 1] << 8));
      v = v * PLAY_GAIN_PCT / 100;
      if (v > 32767) v = 32767;
      if (v < -32768) v = -32768;
      out[2 * i] = out[2 * i + 1] = (int16_t)v;
    }
    size_t written = 0;
    i2s_write(AMP_PORT, out, samples * 4, &written, portMAX_DELAY);
    if (have != usable) in[0] = in[usable];
    have -= usable;
  }
  i2s_zero_dma_buffer(AMP_PORT);
}

// Fetch a spoken prompt from the server and play it. Returns false if it could not.
bool playPrompt(const char *name, const char *lang) {
  WiFiClientSecure c;
  c.setInsecure();
  if (!c.connect(SERVER_HOST, SERVER_PORT)) return false;
  c.printf("GET /prompt?name=%s&lang=%s HTTP/1.1\r\nHost: %s\r\nX-Device-Token: %s\r\nConnection: close\r\n\r\n",
           name, lang, SERVER_HOST, DEVICE_TOKEN);
  uint32_t dl = millis() + 45000UL;
  Body b; Reply r;
  readResponseHead(c, b, r, dl);
  if (r.status != 200) { c.stop(); return false; }
  playBody(c, b, dl);
  c.stop();
  return true;
}

// ---------------------------------------------------------------- button
bool buttonDown() { return digitalRead(BUTTON_PIN) == LOW; }
void waitRelease() { while (buttonDown()) delay(10); delay(60); }
bool buttonPressedDebounced() {
  if (!buttonDown()) return false;
  delay(40);
  return buttonDown();
}

// ---------------------------------------------------------------- one complaint
void errorScreen(const char *en, const unsigned char *ta, int taW, const char *extra = "") {
  screen(en, ta, taW, extra);
  delay(3500);
}

// Returns true if the user pressed the button during the result screen (start next at once).
bool holdScreen(uint32_t ms) {
  uint32_t t0 = millis();
  while (millis() - t0 < ms) {
    if (buttonPressedDebounced()) return true;
    delay(20);
  }
  return false;
}

bool runSession() {
  // 1. network ready?
  if (WiFi.status() != WL_CONNECTED) {
    connectWiFi();
    if (WiFi.status() != WL_CONNECTED) { errorScreen("NO INTERNET", TAMIL(T_NOWIFI), "Check WiFi"); return false; }
  }
  if (lastServerWake == 0 || millis() - lastServerWake > 10UL * 60UL * 1000UL) {
    if (!wakeServer()) { errorScreen("SERVER ERROR", TAMIL(T_ERROR), "Try again later"); return false; }
  }

  // 2. spoken instruction (Tamil by default), recording starts only after it ends
  screen("LISTENING...", TAMIL(T_LISTENING));
  playPrompt("listening", "ta");

  // 3. open the upload connection BEFORE recording so nothing is lost while it connects
  WiFiClientSecure client;
  client.setInsecure();
  if (!client.connect(SERVER_HOST, SERVER_PORT)) {
    errorScreen("NO INTERNET", TAMIL(T_NOWIFI), "Cannot reach server");
    return false;
  }

  // drop the speaker's echo tail from the microphone buffer
  delay(250);
  i2s_zero_dma_buffer(MIC_PORT);
  { int32_t junk[256]; size_t br; uint32_t t = millis(); while (millis() - t < 150) i2s_read(MIC_PORT, junk, sizeof(junk), &br, 20); }

  waitRelease();
  startRecording();

  // 4. stream while recording
  char reqId[24];
  snprintf(reqId, sizeof(reqId), "ESP-%08lX%08lX", (unsigned long)esp_random(), (unsigned long)esp_random());
  static uint8_t cbuf[8 + 2048 + 2];
  bool headerSent = false, netFail = false, stopSent = false;
  uint32_t total = 0, lastOled = 0, startMs = millis();
  bool upSeen = true;                           // button was released by waitRelease()

  while (true) {
    size_t n = xStreamBufferReceive(sb, cbuf + 8, 2048, pdMS_TO_TICKS(20));
    if (n > 0) {
      if (!headerSent) {
        client.printf("POST /upload_audio HTTP/1.1\r\nHost: %s\r\nContent-Type: audio/L16;rate=16000\r\n"
                      "Transfer-Encoding: chunked\r\nX-Device-Token: %s\r\nX-Location: %s\r\n"
                      "X-Request-Id: %s\r\nConnection: close\r\n\r\n",
                      SERVER_HOST, DEVICE_TOKEN, DEVICE_LOCATION, reqId);
        headerSent = true;
      }
      char hex[8];
      int hl = snprintf(hex, sizeof(hex), "%x\r\n", (unsigned)n);
      memcpy(cbuf + 8 - hl, hex, hl);
      cbuf[8 + n] = '\r'; cbuf[8 + n + 1] = '\n';
      size_t want = hl + n + 2;
      if (client.write(cbuf + 8 - hl, want) != want) { netFail = true; recStop = true; }
      total += n;
    }
    if (!stopSent && millis() - lastOled > 500) {
      lastOled = millis();
      uint32_t s = (millis() - startMs) / 1000;
      char line[28];
      snprintf(line, sizeof(line), "%lu:%02lu  press = done", (unsigned long)(s / 60), (unsigned long)(s % 60));
      screen("SPEAK NOW", TAMIL(T_SPEAKNOW), line);
    }
    bool down = buttonDown();
    if (!down) upSeen = true;
    if (down && upSeen && millis() - startMs > MIN_STOP_PRESS_MS && !stopSent) { recStop = true; stopSent = true; }
    if (headerSent && !client.connected()) { netFail = true; recStop = true; }
    if (recDone && xStreamBufferIsEmpty(sb)) break;
    if (netFail && !recActive) break;
  }
  recActive = false;
  waitRelease();
  Serial.printf("Recording ended: reason=%d bytes=%lu speechBlocks=%lu dropped=%lu clipped=%lu gain=%.1f noiseFloor=%.1f\n",
                endReason, (unsigned long)total, (unsigned long)speechBlocks, (unsigned long)dropped,
                (unsigned long)clipped, (float)dbgGain, (float)dbgFloor);

  if (netFail) { client.stop(); errorScreen("NO INTERNET", TAMIL(T_NOWIFI), "Upload failed"); return false; }
  if (!headerSent) {                            // nobody spoke
    client.stop();
    screen("NO VOICE HEARD", TAMIL(T_NOVOICE), "Try again");
    playPrompt("nospeech", "ta");
    return false;
  }
  if (endReason == 4) { screen("TIME LIMIT", TAMIL(T_MAXTIME)); delay(1500); }

  // 5. finish upload and wait for the server
  client.print("0\r\n\r\n");
  screen("PROCESSING...", TAMIL(T_PROCESSING), "please wait");
  uint32_t dl = millis() + 300000UL;            // Whisper on a free CPU can be slow
  Body body; Reply r;
  readResponseHead(client, body, r, dl);

  if (r.status == 200 && r.id.length()) {
    Serial.printf("Saved %s (%s, %s)\n", r.id.c_str(), r.category.c_str(), r.lang.c_str());
    showRegistered(r.id.c_str());
    playBody(client, body, dl);                 // spoken confirmation incl. tracking ID
    client.stop();
    return true;
  }

  Serial.printf("Server error %d: %s\n", r.status, r.message.c_str());
  if (r.message == "Heard nothing")             screen("NO VOICE HEARD", TAMIL(T_NOVOICE), "Speak closer");
  else if (r.message == "Could not understand") screen("NOT UNDERSTOOD", TAMIL(T_NOTCLEAR), "Speak slowly");
  else if (r.message == "Database error")       screen("NOT SAVED", TAMIL(T_SAVEERR), "Try again");
  else { char b[24]; snprintf(b, sizeof(b), "Error %d", r.status); screen("ERROR", TAMIL(T_ERROR), b); }
  if (r.audio) playBody(client, body, dl);      // spoken error message from the server
  client.stop();
  delay(2500);
  return false;
}

// ---------------------------------------------------------------- Arduino
bool startNext = false;

void setup() {
  Serial.begin(115200);
  delay(500);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  u8g2.begin();
  sb = xStreamBufferCreate(STREAM_BYTES, 1);
  setupMic();
  setupAmp();
  xTaskCreatePinnedToCore(recTask, "rec", 6144, NULL, 3, NULL, 1);
  connectWiFi();
  if (WiFi.status() == WL_CONNECTED && wakeServer()) {
#if PLAY_WELCOME
    showHome();
    playPrompt("welcome", "ta");
#endif
  }
  showHome();
}

void loop() {
  if (startNext || buttonPressedDebounced()) {
    startNext = false;
    bool ok = runSession();
    waitRelease();
    // keep the result (tracking ID) on screen until the next press, or 2 minutes
    startNext = holdScreen(ok ? 120000UL : 100UL);
    if (!startNext) showHome();
  }
  delay(10);
}
