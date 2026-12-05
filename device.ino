/*
 * Makkal Kural AI - ESP32 voice complaint device (v3.3)
 *
 * Board : "ESP32 Dev Module"          Libs: U8g2 (olikraus)
 * Files : this .ino + tamil_text.h + secrets.h  (all in the SAME folder)
 * secrets.h must define WIFI_SSIDS[], WIFI_PASSWORDS[], WIFI_NETWORK_COUNT, DEVICE_TOKEN
 *
 * GPIO map (UNCHANGED):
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
 *
 * Changes in v3.3 (from your Serial log: speech rms ~3000 vs noise floor ~1500 = only 2x, so the old
 * detector counted 18 voiced blocks (< 20) and threw the whole recording away):
 *   V. SEND_EVERYTHING = 1: the device no longer decides what is speech. Everything from "SPEAK NOW"
 *      until you press the button is uploaded; the server (Whisper + checks) decides. The voice
 *      detector now only drives the OLED and the automatic end. Thresholds lowered for your room.
 *   L. OLED "SPEAK NOW" shows a live LEVEL BAR. Speak so the bar passes the centre line.
 *   T. Serial tests (Serial Monitor 115200, type one letter + Enter, only while idle):
 *        t = speaker test (1 kHz tone, 3 steps)     m = microphone test (5 s silent + 10 s speaking)
 *
 * Changes in v3.2 (GPIO map, mic detection, Wi-Fi logic, server routes, token: untouched):
 *   S. Speaker: playback is now done by its OWN task that feeds the I2S amplifier from a 1.5 s buffer
 *      (the 48 KB recorder buffer is reused, no extra RAM). Network / TLS stalls can no longer starve the
 *      amplifier (that was the main cause of crackle). 0.5 s pre-buffer, 10 ms fade-in after start or
 *      after a stall (no clicks), the end of every sentence is no longer cut off, and the playback
 *      deadline starts AFTER the server replied (long Whisper waits used to cut the spoken ID short).
 *   O. OLED: I2C runs at 400 kHz (faster screen updates); the last tracking ID is kept and shown on the
 *      idle screen (alternates with the home screen) together with the Wi-Fi state.
 *   R. Recovery: if the reply is lost, GET /result now also speaks the confirmation (device_api.py v3.2
 *      adds the missing /result route; before, that call always got 404).
 *
 * Changes in v3.1 (GPIO, OLED layout, server routes, Wi-Fi logic, token: untouched):
 *   A. Speaker: 0.125 s pre-buffer before playback starts (I2S DMA queue back to 8 x 256),
 *      soft limiter instead of hard clipping, and a [PLAY] log line (bytes, peak level,
 *      network stalls) so quiet / "kiru kiru" audio can be traced to its cause.
 *   B. Processing: the wait for the server's reply is REPLY_WAIT_MS (was 300 s), the OLED
 *      shows the seconds waited, then the device asks GET /result for this upload.
 *   C. "Error 0" means the server sent NO HTTP reply at all. The device now says whether
 *      the connection was closed or timed out, on the OLED and in the Serial Monitor.
 *   D. A single noise spike no longer postpones the end of recording: the silence timer is
 *      refreshed only after KEEP_CONFIRM_BLOCKS voiced blocks in a row.
 *   E. Voice detection (tuned from your Serial logs: room floor ~1600, shouting ~60000):
 *      the noise floor can no longer be pulled up by continuous speech, thresholds are lower,
 *      the start test is "6 of the last 12 blocks voiced", gain may go below 1 (no clipping),
 *      and the OLED shows "no voice yet" / "HEARD ... press=done" so you know when to press.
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
#include <string.h>
#include <algorithm>
#include "secrets.h"      // WIFI_SSIDS, WIFI_PASSWORDS, WIFI_NETWORK_COUNT, DEVICE_TOKEN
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
#define MAX_RECORD_MS      120000   // safety limit (2 min); sent normally, never discarded
#define SEND_EVERYTHING    1        // 1 = upload all audio, the server decides (recommended). 0 = old device-side gating
#define MIN_STOP_PRESS_MS  1500     // ignore the button this long after recording starts

// Microphone (INMP441 sends 24-bit in a 32-bit slot)
#define MIC_RIGHT          0        // 0 = mic L/R pin on GND, 1 = mic L/R pin on 3V3
#define MIC_SHIFT          11       // lower = more raw gain (unchanged from v2)
#define TARGET_RMS         2500.0f  // level the automatic gain aims for (speech)
#define MAX_GAIN           20.0f    // automatic gain limit
#define SPEECH_RATIO       1.6f     // speech = this many times above the noise floor (was 3.0; your room floor is ~1600)
#define SPEECH_ABS         40.0f    // ...plus this much (was 15)
#define KEEP_RATIO         1.4f     // once speaking, softer syllables above this still count (was 2.0)
#define KEEP_ABS           20.0f    // (was 6)
#define MIN_GAIN           0.1f     // gain may drop below 1 so shouting does not clip (was fixed at 1.0)
#define KEEP_CONFIRM_BLOCKS 3       // NEW: voiced blocks in a row needed to refresh the silence timer (48 ms)

// Speech validation (one block = 16 ms).
// A click or a TV burst is usually shorter than ~150 ms; a spoken syllable is longer.
#define START_VOICED       4        // start when this many of the last START_WINDOW blocks are voiced
#define START_WINDOW       12       // (was: 8 voiced blocks IN A ROW, which normal syllable-by-syllable speech rarely gives)
#define MIN_SPEECH_BLOCKS  8        // voiced blocks needed in total, else nothing is uploaded (0.32 s)
#define NF_WARMUP_BLOCKS   25       // no speech decisions during the first 0.4 s
#define NF_WIN             312      // noise floor window: about 5 s of blocks
#define NF_PERCENTILE_DIV  16       // floor = value at 1/16 of the sorted window (was 1/6)
#define NF_CAP_MULT        3.0f     // floor can never exceed this x the quietest level heard since power-on
#define NF_QUIET_RISE      0.0005f  // that remembered quiet level follows a really louder room in ~30 s

// Waiting for the server
#define REPLY_WAIT_MS      90000    // NEW (was 300000): wait this long for the reply, then ask GET /result
#define RESULT_WAIT_MS     60000    // how long to ask GET /result for the saved complaint

// Wi-Fi
#define WIFI_TRY_MS        12000    // time allowed per network

// Speaker
#define PLAY_GAIN_PCT      120      // 100 = as sent by server. Too quiet -> 160. Harsh / distorted -> 80 (run the 't' tone test)
#define PLAY_PREBUFFER_BYTES 16000  // 0.5 s collected before playback starts (uses the recorder's buffer: no extra RAM)
#define PLAY_FADE_SAMPLES  160      // 10 ms fade-in at the start and after a network stall (no clicks)
#define LIMIT_KNEE         20000    // NEW: below this level audio is passed unchanged
#define LIMIT_CEIL         32000    // NEW: soft limiter ceiling (no hard clipping)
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
#define PRE_BLOCKS    30             // 480 ms kept from before speech was confirmed
#define HANG_BLOCKS   44             // 700 ms of audio kept after speech stops
#define HP_R          0.97f          // ~75 Hz high-pass (removes rumble / DC)
#define STREAM_BYTES  49152          // 1.5 s buffer between recorder and uploader

U8G2_SSD1306_128X64_NONAME_F_HW_I2C u8g2(U8G2_R0, U8X8_PIN_NONE);

uint32_t lastServerWake = 0;
char lastId[20] = "";               // last tracking ID, shown on the idle screen

void setLastId(const char *id) { strncpy(lastId, id, sizeof(lastId) - 1); lastId[sizeof(lastId) - 1] = 0; }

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

// SPEAK NOW screen with a live level bar. The centre line is the voice threshold:
// when you speak, the bar must go past it.
void screenSpeak(const char *extra, int pct) {
  if (pct < 0) pct = 0;
  if (pct > 100) pct = 100;
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_7x13B_tr);
  drawCentered("SPEAK NOW", 13);
  drawTamil(TAMIL(T_SPEAKNOW), 19);
  u8g2.drawFrame(4, 37, 120, 9);
  u8g2.drawBox(5, 38, pct * 118 / 100, 7);
  u8g2.drawVLine(64, 34, 15);                         // threshold marker
  u8g2.setFont(u8g2_font_6x10_tr);
  drawCentered(extra, 59);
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

// Idle screen #2: the last tracking ID + Wi-Fi state (alternates with showHome()).
void showLastId() {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_7x13B_tr);
  drawCentered("LAST COMPLAINT", 11);
  drawTamil(TAMIL(T_REGISTERED), 14);
  char line[32];
  snprintf(line, sizeof(line), "ID: %s", lastId);
  drawCentered(line, 44);
  u8g2.setFont(u8g2_font_6x10_tr);
  drawCentered(WiFi.status() == WL_CONNECTED ? "WiFi OK  press=new" : "NO WIFI  press=new", 60);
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
  cfg.dma_buf_count = 8;                                // back to the original 8 (16 used 8 KB more RAM)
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
// Per 16 ms block: high-pass -> level -> noise floor (low percentile of the last ~5 s)
// -> speech decision -> automatic gain -> audio goes to the stream buffer only while
// someone is speaking (plus 480 ms before and 700 ms after).
StreamBufferHandle_t sb;
volatile bool recActive = false, recDone = false, recStop = false, speechSeen = false;
volatile int endReason = 0;        // 1 silence, 2 nobody spoke, 3 button, 4 max time
volatile uint32_t dropped = 0, clipped = 0, speechBlocks = 0;
volatile float dbgGain = 1, dbgFloor = 0, dbgRms = 0, dbgThr = 0;
uint32_t recStartMs = 0, lastSpeechMs = 0;
static int16_t preBuf[PRE_BLOCKS][BLOCK];
static float rmsRing[NF_WIN];
static float rmsTmp[NF_WIN];
static float quietFloor = 1e9f;      // quietest noise level heard so far (kept between complaints)

static void pushBlock(const int16_t *blk) {
  if (xStreamBufferSpacesAvailable(sb) >= BLOCK * 2) xStreamBufferSend(sb, blk, BLOCK * 2, 0);
  else dropped += BLOCK * 2;
}

void recTask(void *) {
  int32_t raw[BLOCK];
  float tmp[BLOCK];
  int16_t pcm[BLOCK];
  float xPrev = 0, yPrev = 0, gain = 1, nf = 2;
  int blocks = 0, speechRun = 0, keepRun = 0, hang = 0, preCount = 0, preHead = 0;
  uint16_t voicedHist = 0;
  int ringCount = 0, ringHead = 0;
  bool wasActive = false;

  for (;;) {
    if (!recActive) { wasActive = false; vTaskDelay(pdMS_TO_TICKS(10)); continue; }
    if (!wasActive) {
      wasActive = true;
      xPrev = yPrev = 0; gain = 1; nf = 2;
      blocks = speechRun = keepRun = hang = preCount = preHead = 0;
      voicedHist = 0;
      ringCount = ringHead = 0;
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

    // Noise floor: a low percentile of the last ~5 s of block levels. Unlike an average
    // of the first 0.4 s it cannot be fixed too high by an echo or an early word, it
    // follows a changing room within seconds, and (being a low percentile) normal pauses
    // between words keep it from climbing during long speech.
    rmsRing[ringHead] = rms;
    ringHead = (ringHead + 1) % NF_WIN;
    if (ringCount < NF_WIN) ringCount++;
    memcpy(rmsTmp, rmsRing, ringCount * sizeof(float));
    int k = ringCount / NF_PERCENTILE_DIV;
    std::nth_element(rmsTmp, rmsTmp + k, rmsTmp + ringCount);
    float p = rmsTmp[k];
    if (p < quietFloor) quietFloor = p;                                          // a quiet moment is remembered at once
    else if (quietFloor < 1e8f) quietFloor += (p - quietFloor) * NF_QUIET_RISE;  // a genuinely louder room is followed slowly
    nf = fminf(p, quietFloor * NF_CAP_MULT);   // continuous talking / shouting can no longer push the floor up
    if (nf < 2) nf = 2;

    float thr = nf * SPEECH_RATIO + SPEECH_ABS;
    bool warm = blocks >= NF_WARMUP_BLOCKS;
    bool isSpeech = warm && rms > thr;
    bool keepSpeech = warm && rms > nf * KEEP_RATIO + KEEP_ABS;   // softer syllables once speaking
    blocks++;

    // automatic gain: pull down fast when loud, creep up slowly when quiet
    if (isSpeech) {
      float want = TARGET_RMS / fmaxf(rms, 1.0f);
      gain += (want - gain) * (want < gain ? 0.3f : 0.01f);
      if (gain < MIN_GAIN) gain = MIN_GAIN;
      if (gain > MAX_GAIN) gain = MAX_GAIN;
      speechBlocks++;
    }
    for (int i = 0; i < BLOCK; i++) {
      float v = tmp[i] * gain;
      if (v > 30000) { v = 30000; clipped++; }
      else if (v < -30000) { v = -30000; clipped++; }
      pcm[i] = (int16_t)v;
    }
    dbgGain = gain; dbgFloor = nf; dbgRms = rms; dbgThr = thr;

    uint32_t now = millis();
    speechRun = isSpeech ? speechRun + 1 : 0;
    voicedHist = (uint16_t)((voicedHist << 1) | (isSpeech ? 1 : 0));
    keepRun = keepSpeech ? keepRun + 1 : 0;
#if SEND_EVERYTHING
    // Every block goes to the server. The detector below only decides the OLED text and the automatic end.
    pushBlock(pcm);
    if (!speechSeen) {
      if (__builtin_popcount(voicedHist & ((1u << START_WINDOW) - 1)) >= START_VOICED) { speechSeen = true; lastSpeechMs = now; }
    } else if (keepRun >= KEEP_CONFIRM_BLOCKS) {
      lastSpeechMs = now;
    }
#else
    if (!speechSeen) {
      memcpy(preBuf[preHead], pcm, sizeof(pcm));
      preHead = (preHead + 1) % PRE_BLOCKS;
      if (preCount < PRE_BLOCKS) preCount++;
      if (__builtin_popcount(voicedHist & ((1u << START_WINDOW) - 1)) >= START_VOICED) {          // start of complaint: real, sustained speech
        speechSeen = true;
        lastSpeechMs = now;
        hang = HANG_BLOCKS;
        int start = (preHead - preCount + PRE_BLOCKS) % PRE_BLOCKS;
        for (int j = 0; j < preCount; j++) pushBlock(preBuf[(start + j) % PRE_BLOCKS]);
      }
    } else {
      // a lone noise spike must not postpone the end of the recording
      if (keepRun >= KEEP_CONFIRM_BLOCKS) { lastSpeechMs = now; hang = HANG_BLOCKS; }
      if (hang > 0) { pushBlock(pcm); if (!keepSpeech) hang--; }
    }
#endif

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

// ---------------------------------------------------------------- Wi-Fi
static const char *wifiReason(wl_status_t s) {
  switch (s) {
    case WL_NO_SSID_AVAIL:   return "network not found (is it 2.4 GHz?)";
    case WL_CONNECT_FAILED:  return "connect failed (wrong password?)";
    case WL_CONNECTION_LOST: return "connection lost";
    case WL_DISCONNECTED:    return "disconnected";
    default:                 return "not connected";
  }
}

static bool tryNetwork(size_t i) {
  Serial.printf("WiFi: trying %s\n", WIFI_SSIDS[i]);
  screen("CONNECTING WIFI", TAMIL(T_WIFI), WIFI_SSIDS[i]);
  WiFi.disconnect(false);
  delay(100);
  WiFi.begin(WIFI_SSIDS[i], WIFI_PASSWORDS[i]);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < WIFI_TRY_MS) { delay(250); Serial.print('.'); }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("\nWiFi connected: %s\nIP address: %s  RSSI: %d dBm\n",
                  WIFI_SSIDS[i], WiFi.localIP().toString().c_str(), WiFi.RSSI());
    return true;
  }
  Serial.printf("\nWiFi %s failed: %s\n", WIFI_SSIDS[i], wifiReason(WiFi.status()));
  return false;
}

// Tries every network from secrets.h, strongest first. Networks the scan did not see
// are skipped (they cannot connect), unless the scan itself failed.
void connectWiFi() {
  screen("CONNECTING WIFI", TAMIL(T_WIFI));
  WiFi.mode(WIFI_STA);
  WiFi.persistent(false);
  WiFi.setAutoReconnect(true);
  WiFi.setSleep(false);

  int rssi[WIFI_NETWORK_COUNT];
  for (size_t i = 0; i < WIFI_NETWORK_COUNT; i++) rssi[i] = -1000;
  int found = WiFi.scanNetworks();
  Serial.printf("WiFi scan: %d networks\n", found);
  for (int n = 0; n < found; n++) {
    String ssid = WiFi.SSID(n);
    for (size_t i = 0; i < WIFI_NETWORK_COUNT; i++) {
      if (ssid == WIFI_SSIDS[i] && WiFi.RSSI(n) > rssi[i]) rssi[i] = WiFi.RSSI(n);
    }
  }
  WiFi.scanDelete();

  bool tried[WIFI_NETWORK_COUNT];
  for (size_t i = 0; i < WIFI_NETWORK_COUNT; i++) tried[i] = false;
  for (size_t round = 0; round < WIFI_NETWORK_COUNT; round++) {
    int best = -1;
    for (size_t i = 0; i < WIFI_NETWORK_COUNT; i++) {
      if (tried[i]) continue;
      if (found > 0 && rssi[i] == -1000) continue;        // not in range
      if (best < 0 || rssi[i] > rssi[best]) best = (int)i;
    }
    if (best < 0) break;
    tried[best] = true;
    if (tryNetwork((size_t)best)) return;
  }
  Serial.println("WiFi: no known network could be joined");
}

// ---------------------------------------------------------------- network helpers
// Free Render servers sleep; /health wakes them (can take about a minute).
bool wakeServer() {
  screen("SERVER STARTING", TAMIL(T_SERVERWAIT), "up to 1 minute");
  WiFiClientSecure client;
  client.setInsecure();
  HTTPClient http;
  http.setTimeout(60000);
  if (!http.begin(client, String("https://") + SERVER_HOST + "/health")) return false;
  int code = http.GET();
  char err[100] = "";
  if (code < 0) client.lastError(err, sizeof(err));     // exact TLS / memory error text
  http.end();
  Serial.printf("health -> %d%s\n", code, code < 0 ? " (connection/TLS error)" : "");
  if (code < 0) {
    IPAddress ip;
    int ok = WiFi.hostByName(SERVER_HOST, ip);
    Serial.printf("[HEALTH] TLS error: %s | DNS: %s | free heap=%u  largest block=%u\n",
                  err[0] ? err : "(none)", ok == 1 ? ip.toString().c_str() : "FAILED",
                  (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());
  }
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

// Soft limiter: linear up to LIMIT_KNEE, then smoothly approaches LIMIT_CEIL (no hard clipping).
static inline int16_t softLimit(int32_t v) {
  int32_t a = (v < 0) ? -v : v;
  if (a > LIMIT_KNEE) {
    int32_t room = LIMIT_CEIL - LIMIT_KNEE;
    int32_t e = a - LIMIT_KNEE;
    a = LIMIT_KNEE + (e * room) / (e + room);
  }
  if (a > 32767) a = 32767;
  return (int16_t)((v < 0) ? -a : a);
}

// ---------------------------------------------------------------- speaker player task
// The network side (playBody) only FILLS the stream buffer `sb`. This task EMPTIES it into the
// I2S amplifier without ever waiting for the network, so a slow TLS read or a Wi-Fi hiccup can no
// longer leave a gap in the audio (gaps are what you hear as crackle / "kir kir").
// `sb` is the recorder's buffer: it is idle while the speaker plays, so no extra RAM is needed.
volatile bool playActive = false, playNetDone = false, playDone = false;
volatile uint32_t playUnderruns = 0;
volatile int playPeak = 0;

void playTask(void *) {
  int16_t in[256];                         // 256 mono samples = 16 ms
  static int16_t out[512];                 // the same samples twice (L + R)
  bool started = false, starved = false;
  int ramp = 0;

  for (;;) {
    if (!playActive) { started = false; vTaskDelay(pdMS_TO_TICKS(10)); continue; }

    if (!started) {                        // collect the pre-buffer first
      bool nd = playNetDone;               // read BEFORE the byte count (see end-of-stream test below)
      size_t avail = xStreamBufferBytesAvailable(sb);
      if (avail >= PLAY_PREBUFFER_BYTES || (nd && avail > 0)) { started = true; starved = false; ramp = 0; }
      else if (nd) { playActive = false; playDone = true; }        // the server sent no audio at all
      else vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }

    bool nd = playNetDone;                 // if this was already true, everything is in the buffer
    size_t n = xStreamBufferReceive(sb, in, sizeof(in), pdMS_TO_TICKS(20));
    if (n == 0) {
      if (nd) {                            // end of audio: let the queued tail play out, then silence
        memset(out, 0, sizeof(out));
        size_t w = 0;
        for (int i = 0; i < 9; i++) i2s_write(AMP_PORT, out, sizeof(out), &w, portMAX_DELAY);   // > the 8 x 256 DMA frames
        i2s_zero_dma_buffer(AMP_PORT);
        started = false; playActive = false; playDone = true;
      } else if (!starved) {               // network too slow: wait quietly, fade in again afterwards
        starved = true; playUnderruns++; ramp = 0;
      }
      continue;
    }
    starved = false;

    int samples = (int)(n / 2);
    for (int i = 0; i < samples; i++) {
      int32_t v = in[i];
      int32_t pk = v < 0 ? -v : v;
      if (pk > playPeak) playPeak = pk;                      // level as SENT by the server
      v = v * PLAY_GAIN_PCT / 100;
      if (ramp < PLAY_FADE_SAMPLES) { v = v * ramp / PLAY_FADE_SAMPLES; ramp++; }
      out[2 * i] = out[2 * i + 1] = softLimit(v);
    }
    size_t written = 0;
    i2s_write(AMP_PORT, out, samples * 4, &written, portMAX_DELAY);
  }
}

// Play raw 16-bit mono 16 kHz PCM that arrives over the socket (returns when it has been spoken).
// `deadline` must be a FRESH one (millis() + something): do not reuse the long wait for the reply.
void playBody(WiFiClientSecure &c, Body &b, uint32_t deadline) {
  static uint8_t rd[1024];
  int have = 0;
  uint32_t total = 0;
  bool riff = false;

  xStreamBufferReset(sb);
  playUnderruns = 0; playPeak = 0; playDone = false; playNetDone = false;
  playActive = true;

  while (true) {
    if (xStreamBufferSpacesAvailable(sb) < sizeof(rd)) {      // buffer full: the speaker is still busy
      if (millis() > deadline || playDone) break;
      delay(4);
      continue;
    }
    int n = bodyRead(c, b, rd + have, sizeof(rd) - have, deadline);
    if (n <= 0) break;
    if (total == 0 && have == 0 && n >= 4) riff = (memcmp(rd, "RIFF", 4) == 0);
    total += n;
    have += n;
    int usable = have & ~1;                                   // only whole 16-bit samples go in
    if (usable) xStreamBufferSend(sb, rd, usable, pdMS_TO_TICKS(1000));
    if (have != usable) rd[0] = rd[usable];
    have -= usable;
  }
  playNetDone = true;
  uint32_t t = millis();
  while (!playDone && millis() - t < 60000UL) delay(5);       // wait until everything has been spoken
  if (!playDone) { playActive = false; i2s_zero_dma_buffer(AMP_PORT); }   // safety: never stay stuck

  int peak = playPeak;
  Serial.printf("[PLAY] received=%lu bytes (%.1f s)  peak=%d of 32767  underruns=%lu%s\n",
                (unsigned long)total, total / 32000.0f, peak, (unsigned long)playUnderruns,
                total == 0 ? "  <-- NO AUDIO DATA RECEIVED"
                : riff ? "  <-- looks like a WAV file, not raw PCM"
                : peak < 300 ? "  <-- audio from server is (almost) silent"
                : peak > 30000 ? "  <-- server audio is very loud: lower PLAY_GAIN_PCT / use device_api.py v3.2"
                : playUnderruns > 0 ? "  <-- network stalled: weak Wi-Fi?" : "");
}

// Fetch a spoken prompt from the server and play it. Returns false if it could not.
bool playPrompt(const char *name, const char *lang) {
  WiFiClientSecure c;
  c.setInsecure();
  if (!c.connect(SERVER_HOST, SERVER_PORT)) {
    Serial.printf("[PROMPT] %s: cannot connect to server\n", name);
    return false;
  }
  c.printf("GET /prompt?name=%s&lang=%s HTTP/1.1\r\nHost: %s\r\nX-Device-Token: %s\r\nConnection: close\r\n\r\n",
           name, lang, SERVER_HOST, DEVICE_TOKEN);
  uint32_t dl = millis() + 45000UL;
  Body b; Reply r;
  readResponseHead(c, b, r, dl);
  Serial.printf("[PROMPT] %s/%s -> HTTP %d\n", name, lang, r.status);
  if (r.status != 200) { c.stop(); return false; }
  playBody(c, b, millis() + 45000UL);
  c.stop();
  return true;
}

// Asks the server for the saved complaint that belongs to THIS upload (same X-Request-Id).
// Used only when the normal reply was lost; the ID always comes from the database.
// When found it shows the ID and speaks the confirmation (GET /result returns the audio).
bool fetchResult(const char *reqId, uint32_t maxWaitMs) {
  uint32_t t0 = millis();
  while (millis() - t0 < maxWaitMs) {
    WiFiClientSecure c;
    c.setInsecure();
    if (c.connect(SERVER_HOST, SERVER_PORT)) {
      c.printf("GET /result?request_id=%s HTTP/1.1\r\nHost: %s\r\nX-Device-Token: %s\r\nConnection: close\r\n\r\n",
               reqId, SERVER_HOST, DEVICE_TOKEN);
      Body b; Reply r;
      readResponseHead(c, b, r, millis() + 30000UL);          // the server builds the spoken ID first
      if (r.status == 200 && r.id.length()) {
        setLastId(r.id.c_str());
        showRegistered(r.id.c_str());
        playBody(c, b, millis() + 45000UL);
        c.stop();
        return true;
      }
      c.stop();
    }
    delay(4000);
  }
  return false;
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
  uint32_t total = 0, lastOled = 0, lastDbg = 0, startMs = millis();
  bool upSeen = true;                           // button was released by waitRelease()
  float levelSm = 0;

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
    if (!stopSent && millis() - lastOled > 150) {
      lastOled = millis();
      uint32_t s = (millis() - startMs) / 1000;
      char line[28];
      if (speechSeen) snprintf(line, sizeof(line), "OK %lu:%02lu  press=end", (unsigned long)(s / 60), (unsigned long)(s % 60));
      else            snprintf(line, sizeof(line), "waiting %lu:%02lu", (unsigned long)(s / 60), (unsigned long)(s % 60));
      float thr = dbgThr; if (thr < 1) thr = 1;
      levelSm = 0.6f * levelSm + 0.4f * (float)dbgRms;           // smoothed so the bar is readable
      screenSpeak(line, (int)(50.0f * levelSm / thr));
    }
    if (millis() - lastDbg > 1000) {              // numbers for tuning (Serial Monitor, 115200)
      lastDbg = millis();
      Serial.printf("level rms=%.0f  threshold=%.0f  floor=%.0f  voicedBlocks=%lu  speechSeen=%d\n",
                    (float)dbgRms, (float)dbgThr, (float)dbgFloor, (unsigned long)speechBlocks, (int)speechSeen);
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
#if SEND_EVERYTHING
  if (speechBlocks < MIN_SPEECH_BLOCKS) Serial.printf("[NOTE] only %lu voiced blocks (weak voice?) - uploading anyway, the server decides\n", (unsigned long)speechBlocks);
  if (total < 16000) {                          // under 0.5 s of audio: the server would refuse it anyway
    Serial.printf("Rejected on device: only %lu bytes recorded\n", (unsigned long)total);
#else
  if (speechBlocks < MIN_SPEECH_BLOCKS) {       // a click, a TV burst or noise: abandon, nothing is saved
    Serial.printf("Rejected on device: %lu voiced blocks, need %d\n", (unsigned long)speechBlocks, MIN_SPEECH_BLOCKS);
#endif
    client.stop();                              // the request is never completed, so the server saves nothing
    screen("NO VOICE HEARD", TAMIL(T_NOVOICE), "Speak closer");
    playPrompt("nospeech", "ta");
    return false;
  }
  if (endReason == 4) { screen("TIME LIMIT", TAMIL(T_MAXTIME)); delay(1500); }

  // 5. finish upload and wait for the server
  client.print("0\r\n\r\n");
  screen("PROCESSING...", TAMIL(T_PROCESSING), "please wait");
  uint32_t waitStart = millis();
  uint32_t dl = waitStart + REPLY_WAIT_MS;
  {
    uint32_t lastShow = 0;                      // show how long we have been waiting
    while (!client.available() && client.connected() && millis() < dl) {
      if (millis() - lastShow > 1000) {
        lastShow = millis();
        char w[24];
        snprintf(w, sizeof(w), "waiting %lus", (unsigned long)((millis() - waitStart) / 1000));
        screen("PROCESSING...", TAMIL(T_PROCESSING), w);
      }
      delay(20);
    }
  }
  Body body; Reply r;
  readResponseHead(client, body, r, dl);
  uint32_t waited = millis() - waitStart;
  bool timedOut = (waited >= REPLY_WAIT_MS - 500);
  Serial.printf("[REPLY] status=%d after %lu ms, connection %s%s\n", r.status, (unsigned long)waited,
                client.connected() ? "open" : "closed", (r.status == 0 && timedOut) ? ", TIMED OUT" : "");

  if (r.status == 200 && r.id.length()) {
    Serial.printf("Saved %s (%s, %s)\n", r.id.c_str(), r.category.c_str(), r.lang.c_str());
    setLastId(r.id.c_str());
    showRegistered(r.id.c_str());
    playBody(client, body, millis() + 45000UL); // spoken confirmation incl. tracking ID (fresh deadline)
    client.stop();
    return true;
  }

  // The server's own errors always carry X-Message. No X-Message (and not 401/422) means the
  // reply never arrived properly (timeout, proxy error, 200 without ID) while the complaint
  // may already be saved, so ask for the result of THIS upload instead of showing an error.
  bool lost = r.message.length() == 0 && r.status != 401 && r.status != 422;
  client.stop();
  if (lost) {
    Serial.printf("Reply lost (status %d). Asking the server for request %s\n", r.status, reqId);
    screen("PLEASE WAIT", TAMIL(T_WAIT), "checking result");
    if (fetchResult(reqId, RESULT_WAIT_MS)) {
      Serial.println("Recovered the saved complaint from GET /result");
      return true;
    }
  }

  Serial.printf("Server error %d: %s\n", r.status, r.message.c_str());
  if (r.message == "Heard nothing")             screen("NO VOICE HEARD", TAMIL(T_NOVOICE), "Speak closer");
  else if (r.message == "Could not understand") screen("NOT UNDERSTOOD", TAMIL(T_NOTCLEAR), "Speak slowly");
  else if (r.message == "Database error")       screen("NOT SAVED", TAMIL(T_SAVEERR), "Try again");
  else if (r.status == 0)                       screen("SERVER ERROR", TAMIL(T_ERROR), timedOut ? "no reply: timeout" : "no reply: closed");
  else { char eb[24]; snprintf(eb, sizeof(eb), "Error %d", r.status); screen("ERROR", TAMIL(T_ERROR), eb); }
  delay(2500);
  return false;
}

// ---------------------------------------------------------------- Serial tests (type t or m + Enter)
static void msg2(const char *a, const char *b) {
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_7x13B_tr);
  drawCentered(a, 20);
  u8g2.setFont(u8g2_font_6x10_tr);
  drawCentered(b, 42);
  u8g2.sendBuffer();
}

// 1 kHz tone straight to the amplifier (no server, no network, no limiter, no gain).
// A clean tone that is just quiet -> raise GAIN pin / PLAY_GAIN_PCT. A buzzing tone -> power, wiring or speaker.
void speakerTest() {
  static int16_t out[512];
  const int peaks[3] = {8000, 16000, 24000};
  Serial.println("[SPEAKER TEST] 3 steps of 2 s: peak 8000 (25%), 16000 (50%), 24000 (75%). Tell me which step first sounds buzzy.");
  for (int st = 0; st < 3; st++) {
    char b[24]; snprintf(b, sizeof(b), "step %d of 3", st + 1);
    msg2("SPEAKER TEST", b);
    Serial.printf("  step %d: peak %d\n", st + 1, peaks[st]);
    for (int i = 0; i < 256; i++) { int16_t v = (int16_t)(peaks[st] * sinf(2.0f * 3.14159265f * i / 16.0f)); out[2 * i] = out[2 * i + 1] = v; }
    size_t w = 0;
    for (int n = 0; n < 125; n++) i2s_write(AMP_PORT, out, sizeof(out), &w, portMAX_DELAY);   // 125 x 16 ms = 2 s
    memset(out, 0, sizeof(out));
    for (int n = 0; n < 40; n++) i2s_write(AMP_PORT, out, sizeof(out), &w, portMAX_DELAY);    // 0.6 s pause
  }
  i2s_zero_dma_buffer(AMP_PORT);
  Serial.println("[SPEAKER TEST] done");
}

// Microphone meter: 5 s silent, then 10 s speaking normally. Prints the numbers the detector uses.
void micTest() {
  static int32_t raw[BLOCK];
  float xPrev = 0, yPrev = 0, winSum = 0, silentSum = 0, speakMax = 0;
  int winN = 0, silentN = 0;
  int32_t rawMin = 0, rawMax = 0;
  Serial.println("[MIC TEST] 0-5 s: stay SILENT.  5-15 s: speak normally, as far from the mic as you will really be.");
  msg2("MIC TEST", "stay silent...");
  i2s_zero_dma_buffer(MIC_PORT);
  size_t br = 0;
  uint32_t t0 = millis(), lastPrint = t0;
  bool announced = false;
  while (millis() - t0 < 15000UL) {
    i2s_read(MIC_PORT, raw, sizeof(raw), &br, pdMS_TO_TICKS(100));
    if (br < sizeof(raw)) continue;
    float sumSq = 0;
    for (int i = 0; i < BLOCK; i++) {
      int32_t sh = raw[i] >> MIC_SHIFT;
      if (sh < rawMin) rawMin = sh;
      if (sh > rawMax) rawMax = sh;
      float x = (float)sh, y = x - xPrev + HP_R * yPrev;
      xPrev = x; yPrev = y; sumSq += y * y;
    }
    winSum += sumSq / BLOCK; winN++;
    uint32_t now = millis();
    bool speakPhase = (now - t0) >= 5000UL;
    if (speakPhase && !announced) { announced = true; msg2("MIC TEST", "SPEAK NOW"); Serial.println(">>> SPEAK NOW <<<"); }
    if (now - lastPrint >= 250) {
      lastPrint = now;
      float rms = sqrtf(winSum / winN);
      winSum = 0; winN = 0;
      if (!speakPhase) { silentSum += rms; silentN++; } else if (rms > speakMax) speakMax = rms;
      int bar = (int)(rms / 150.0f); if (bar > 50) bar = 50;
      char bars[52]; memset(bars, '#', bar); bars[bar] = 0;
      Serial.printf("%s rms=%6.0f %s\n", speakPhase ? "SPEAK " : "SILENT", rms, bars);
    }
  }
  float floorAvg = silentN ? silentSum / silentN : 0;
  float ratio = floorAvg > 1 ? speakMax / floorAvg : 0;
  Serial.printf("[MIC TEST] raw range after shift: %ld .. %ld %s\n", (long)rawMin, (long)rawMax,
                (rawMin == 0 && rawMax == 0) ? " <-- ALL ZERO: mic not wired / wrong SD pin / L-R pin" : "");
  Serial.printf("[MIC TEST] silent average=%.0f   loudest speaking=%.0f   ratio=%.1f\n", floorAvg, speakMax, ratio);
  Serial.println(ratio >= 6 ? "[MIC TEST] GOOD: voice is clearly above the noise."
               : ratio >= 3 ? "[MIC TEST] OK: usable with v3.3 settings. Move the mic closer / reduce fan noise if you can."
                            : "[MIC TEST] POOR: voice barely above the noise. Mic wiring / power noise / mic too far or facing away.");
  char b[24]; snprintf(b, sizeof(b), "ratio %.1f", ratio);
  msg2("MIC TEST DONE", b);
  delay(3000);
}

// ---------------------------------------------------------------- Arduino
bool startNext = false;

void setup() {
  Serial.begin(115200);
  delay(500);
  pinMode(BUTTON_PIN, INPUT_PULLUP);
  u8g2.begin();
  u8g2.setBusClock(400000);                 // SSD1306 supports 400 kHz: screen updates take ~25 ms instead of ~90 ms
  sb = xStreamBufferCreate(STREAM_BYTES, 1);
  setupMic();
  setupAmp();
  xTaskCreatePinnedToCore(recTask, "rec", 6144, NULL, 3, NULL, 1);
  xTaskCreatePinnedToCore(playTask, "play", 4096, NULL, 4, NULL, 1);
  Serial.printf("[MEM] free heap=%u  largest block=%u  (TLS needs a largest block of about 50000+)\n",
                (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());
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
  if (Serial.available()) {                       // idle only: t = speaker test, m = microphone test
    int ch = Serial.read();
    if (ch == 't' || ch == 'T') { speakerTest(); showHome(); return; }
    if (ch == 'm' || ch == 'M') { micTest(); showHome(); return; }
  }
  static uint32_t lastWifiCheck = 0, lastFlip = 0;
  static bool showingLast = false;
  if (startNext || buttonPressedDebounced()) {
    startNext = false;
    bool ok = runSession();
    waitRelease();
    // keep the result (tracking ID) on screen until the next press, or 2 minutes
    startNext = holdScreen(ok ? 120000UL : 100UL);
    if (!startNext) showHome();
    showingLast = false;
    lastFlip = millis();
  } else if (WiFi.status() != WL_CONNECTED && millis() - lastWifiCheck > 15000UL) {
    lastWifiCheck = millis();           // rejoin while idle so the next press works at once
    connectWiFi();
    showHome();
    showingLast = false;
    lastFlip = millis();
  } else if (lastId[0] && millis() - lastFlip > 5000UL) {
    lastFlip = millis();                // idle: alternate home screen <-> last tracking ID
    showingLast = !showingLast;
    if (showingLast) showLastId(); else showHome();
  }
  delay(10);
}
