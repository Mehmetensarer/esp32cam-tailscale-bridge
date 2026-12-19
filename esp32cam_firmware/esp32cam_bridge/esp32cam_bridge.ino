#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <lwip/sockets.h>
#include <string.h>
#include <stdlib.h>

#include "esp_camera.h"
#include "esp_http_server.h"
#include "esp_wifi.h"
#include "esp_timer.h"
#include "soc/soc.h"
#include "soc/rtc_cntl_reg.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include "camera_pins.h"
#include "secrets.h"

static const char *STREAM_CONTENT_TYPE = "multipart/x-mixed-replace;boundary=espcamframe";
static const char *STREAM_PART = "\r\n--espcamframe\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n";

static httpd_handle_t g_controlHttpd = NULL;
static httpd_handle_t g_streamHttpd = NULL;
static SemaphoreHandle_t g_camMutex = NULL;

static volatile bool g_sleeping = true;
static volatile bool g_cameraReady = false;
static volatile bool g_streaming = false;
static volatile bool g_streamStopRequested = false;
static volatile bool g_sleepRequested = false;
static volatile bool g_flashOn = false;
static volatile float g_streamFps = 0.0f;

static framesize_t g_prefFramesize = FRAMESIZE_VGA;
static int g_prefQuality = 20;
static int g_prefBrightness = 0;
static int g_prefContrast = 1;
static int g_prefSaturation = 0;
static int g_prefAeLevel = 0;
static int g_prefGainCeiling = 3;  // GAINCEILING_16X
static int g_prefHMirror = 0;
static int g_prefVFlip = 0;
static String g_cachedBridgeIp = "";
static unsigned long g_lastActivityMs = 0;
static unsigned long g_lastRegisterMs = 0;
static unsigned long g_lastWifiAttemptMs = 0;
static bool g_mdnsStarted = false;

static const unsigned long REGISTER_INTERVAL_MS = 60000UL;
static const unsigned long WIFI_RETRY_INTERVAL_MS = 10000UL;

static const char *framesizeToStr(framesize_t fs) {
  switch (fs) {
    case FRAMESIZE_QVGA: return "qvga";
    case FRAMESIZE_CIF:  return "cif";
    case FRAMESIZE_HVGA: return "hvga";
    case FRAMESIZE_VGA:  return "vga";
    case FRAMESIZE_SVGA: return "svga";
    default:             return "vga";
  }
}

static bool parseFramesize(const char *s, framesize_t *out) {
  if (!s || !out) return false;
  if (strcmp(s, "qvga") == 0) { *out = FRAMESIZE_QVGA; return true; }
  if (strcmp(s, "cif") == 0)  { *out = FRAMESIZE_CIF;  return true; }
  if (strcmp(s, "hvga") == 0) { *out = FRAMESIZE_HVGA; return true; }
  if (strcmp(s, "vga") == 0)  { *out = FRAMESIZE_VGA;  return true; }
  if (strcmp(s, "svga") == 0) { *out = FRAMESIZE_SVGA; return true; }
  return false;
}

static bool constantTimeEquals(const char *a, const char *b) {
  if (!a || !b) return false;
  size_t lenA = strlen(a);
  size_t lenB = strlen(b);
  size_t maxLen = lenA > lenB ? lenA : lenB;
  unsigned char diff = (lenA != lenB) ? 1 : 0;
  for (size_t i = 0; i < maxLen; i++) {
    unsigned char ca = (i < lenA) ? (unsigned char)a[i] : 0;
    unsigned char cb = (i < lenB) ? (unsigned char)b[i] : 0;
    diff |= (ca ^ cb);
  }
  return diff == 0;
}

static bool verifyApiKey(httpd_req_t *req) {
  size_t hdrLen = httpd_req_get_hdr_value_len(req, "X-API-Key");
  if (hdrLen == 0 || hdrLen > 128) {
    httpd_resp_set_status(req, "401 Unauthorized");
    httpd_resp_set_type(req, "application/json");
    httpd_resp_send(req, "{\"error\":\"unauthorized\"}", HTTPD_RESP_USE_STRLEN);
    return false;
  }

  char buf[129];
  if (httpd_req_get_hdr_value_str(req, "X-API-Key", buf, sizeof(buf)) != ESP_OK) {
    httpd_resp_set_status(req, "401 Unauthorized");
    httpd_resp_set_type(req, "application/json");
    httpd_resp_send(req, "{\"error\":\"unauthorized\"}", HTTPD_RESP_USE_STRLEN);
    return false;
  }

  if (!constantTimeEquals(buf, ESP_API_KEY)) {
    httpd_resp_set_status(req, "401 Unauthorized");
    httpd_resp_set_type(req, "application/json");
    httpd_resp_send(req, "{\"error\":\"unauthorized\"}", HTTPD_RESP_USE_STRLEN);
    return false;
  }
  return true;
}

static void buildStatusJson(char *out, size_t outSize) {
  String ipStr = WiFi.isConnected() ? WiFi.localIP().toString() : String("0.0.0.0");
  int rssi = WiFi.isConnected() ? WiFi.RSSI() : 0;
  unsigned long uptimeSec = millis() / 1000UL;
  uint32_t cpuMhz = getCpuFrequencyMhz();
  uint32_t freeHeap = ESP.getFreeHeap();

  snprintf(
      out,
      outSize,
      "{\"sleeping\":%s,\"camera_ready\":%s,\"streaming\":%s,"
      "\"rssi\":%d,\"ip\":\"%s\",\"uptime_s\":%lu,"
      "\"framesize\":\"%s\",\"quality\":%d,\"flash\":%s,"
      "\"brightness\":%d,\"contrast\":%d,\"saturation\":%d,"
      "\"ae_level\":%d,\"gainceiling\":%d,\"hmirror\":%d,\"vflip\":%d,"
      "\"fps\":%.1f,\"cpu_mhz\":%u,\"free_heap\":%u,\"psram\":%s}",
      g_sleeping ? "true" : "false",
      g_cameraReady ? "true" : "false",
      g_streaming ? "true" : "false",
      rssi,
      ipStr.c_str(),
      uptimeSec,
      framesizeToStr(g_prefFramesize),
      g_prefQuality,
      g_flashOn ? "true" : "false",
      g_prefBrightness,
      g_prefContrast,
      g_prefSaturation,
      g_prefAeLevel,
      g_prefGainCeiling,
      g_prefHMirror,
      g_prefVFlip,
      (double)g_streamFps,
      (unsigned int)cpuMhz,
      (unsigned int)freeHeap,
      psramFound() ? "true" : "false"
  );
}

static esp_err_t sendStatusJson(httpd_req_t *req, const char *httpStatus) {
  char json[512];
  buildStatusJson(json, sizeof(json));
  httpd_resp_set_status(req, httpStatus);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, json, HTTPD_RESP_USE_STRLEN);
}

static void applySensorSettings(sensor_t *s) {
  if (s == NULL) return;
  s->set_framesize(s, psramFound() ? g_prefFramesize : FRAMESIZE_CIF);
  s->set_quality(s, g_prefQuality);
  s->set_brightness(s, g_prefBrightness);
  s->set_contrast(s, g_prefContrast);
  s->set_saturation(s, g_prefSaturation);
  s->set_sharpness(s, 1);
  // Fast indoor AE/AGC tuning: disable slow night-mode AEC2, allow 16X gain, clean noise
  s->set_exposure_ctrl(s, 1);
  s->set_aec2(s, 0);
  s->set_ae_level(s, g_prefAeLevel);
  s->set_gain_ctrl(s, 1);
  s->set_gainceiling(s, (gainceiling_t)g_prefGainCeiling);
  s->set_bpc(s, 1);
  s->set_wpc(s, 1);
  s->set_raw_gma(s, 1);
  s->set_lenc(s, 0);
  s->set_dcw(s, 1);
  s->set_whitebal(s, 1);
  s->set_awb_gain(s, 1);
  s->set_hmirror(s, g_prefHMirror);
  s->set_vflip(s, g_prefVFlip);
}

static bool initCameraHardware() {
  camera_config_t config;
  memset(&config, 0, sizeof(config));
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;

  if (psramFound()) {
    config.frame_size = g_prefFramesize;
    config.jpeg_quality = g_prefQuality;
    config.fb_count = 3;
    config.fb_location = CAMERA_FB_IN_PSRAM;
    config.grab_mode = CAMERA_GRAB_LATEST;
  } else {
    config.frame_size = FRAMESIZE_CIF;
    config.jpeg_quality = 16;
    config.fb_count = 1;
    config.fb_location = CAMERA_FB_IN_DRAM;
    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  }

  // Wake OV2640 sensor from hardware power-down
  pinMode(PWDN_GPIO_NUM, OUTPUT);
  digitalWrite(PWDN_GPIO_NUM, LOW);
  delay(35);

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("[CAM] First init failed (0x%x), cycling PWDN and retrying...\n", err);
    digitalWrite(PWDN_GPIO_NUM, HIGH);
    delay(60);
    digitalWrite(PWDN_GPIO_NUM, LOW);
    delay(60);
    err = esp_camera_init(&config);
    if (err != ESP_OK) {
      Serial.printf("[CAM] Retry init failed: 0x%x\n", err);
      digitalWrite(PWDN_GPIO_NUM, HIGH);
      return false;
    }
  }

  applySensorSettings(esp_camera_sensor_get());

  // Discard 2 warmup frames so AGC/AWB stabilizes before streaming
  for (int i = 0; i < 2; i++) {
    camera_fb_t *fb = esp_camera_fb_get();
    if (fb) {
      esp_camera_fb_return(fb);
    }
    delay(20);
  }

  return true;
}

static bool wakeCamera() {
  if (xSemaphoreTake(g_camMutex, pdMS_TO_TICKS(5000)) != pdTRUE) {
    return false;
  }

  if (!g_sleeping && g_cameraReady) {
    g_lastActivityMs = millis();
    xSemaphoreGive(g_camMutex);
    return true;
  }

  Serial.println("[POWER] Waking camera from sleep mode...");
  setCpuFrequencyMhz(240);
  WiFi.setSleep(false);
  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_wifi_set_max_tx_power(78);

  bool ok = initCameraHardware();
  if (ok) {
    g_cameraReady = true;
    g_sleeping = false;
    g_streamStopRequested = false;
    g_lastActivityMs = millis();
    digitalWrite(STATUS_LED_PIN, LOW);  // Onboard LED ON when awake
    Serial.println("[POWER] Camera awake and ready.");
  } else {
    g_cameraReady = false;
    g_sleeping = true;
    setCpuFrequencyMhz(80);
    esp_wifi_set_ps(WIFI_PS_MIN_MODEM);
    digitalWrite(STATUS_LED_PIN, HIGH);
    Serial.println("[POWER] Camera wake failed; returning to low-power state.");
  }

  xSemaphoreGive(g_camMutex);
  return ok;
}

static void enterSleepMode() {
  g_streamStopRequested = true;

  // Wait up to 600ms for active stream handler to drop out cleanly
  unsigned long waitStart = millis();
  while (g_streaming && (millis() - waitStart < 600)) {
    delay(15);
  }

  if (xSemaphoreTake(g_camMutex, pdMS_TO_TICKS(5000)) != pdTRUE) {
    return;
  }

  Serial.println("[POWER] Entering cool/sleep mode (camera OFF + Modem Sleep)...");

  if (g_cameraReady) {
    esp_camera_deinit();
    g_cameraReady = false;
  }

  // Cut OV2640 sensor power and disable LEDs
  pinMode(PWDN_GPIO_NUM, OUTPUT);
  digitalWrite(PWDN_GPIO_NUM, HIGH);

  g_flashOn = false;
  digitalWrite(FLASH_LED_PIN, LOW);
  digitalWrite(STATUS_LED_PIN, HIGH);  // Active LOW -> HIGH turns LED off

  g_sleeping = true;
  g_streamStopRequested = false;

  // Lower CPU clock and enable Wi-Fi Modem Sleep to minimize heat
  setCpuFrequencyMhz(80);
  esp_wifi_set_ps(WIFI_PS_MIN_MODEM);

  xSemaphoreGive(g_camMutex);
  Serial.println("[POWER] Sleep mode active (80 MHz + WIFI_PS_MIN_MODEM).");
}

static esp_err_t statusHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;
  return sendStatusJson(req, "200 OK");
}

static esp_err_t wakeHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;
  if (!wakeCamera()) {
    return sendStatusJson(req, "500 Internal Server Error");
  }
  return sendStatusJson(req, "200 OK");
}

static esp_err_t sleepHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;
  g_streamStopRequested = true;
  g_sleepRequested = true;
  return sendStatusJson(req, "200 OK");
}

static esp_err_t ledHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;

  char query[64];
  char val[16];
  if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK &&
      httpd_query_key_value(query, "on", val, sizeof(val)) == ESP_OK) {
    bool wantOn = (strcmp(val, "1") == 0 || strcmp(val, "true") == 0);
    if (g_sleeping) {
      g_flashOn = false;
      digitalWrite(FLASH_LED_PIN, LOW);
    } else {
      g_flashOn = wantOn;
      digitalWrite(FLASH_LED_PIN, wantOn ? HIGH : LOW);
      g_lastActivityMs = millis();
    }
  }
  return sendStatusJson(req, "200 OK");
}

static esp_err_t configHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;

  char query[256];
  if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK) {
    char val[24];
    if (httpd_query_key_value(query, "framesize", val, sizeof(val)) == ESP_OK) {
      framesize_t parsed;
      if (parseFramesize(val, &parsed)) g_prefFramesize = parsed;
    }
    if (httpd_query_key_value(query, "quality", val, sizeof(val)) == ESP_OK) {
      int q = atoi(val);
      if (q >= 10 && q <= 40) g_prefQuality = q;
    }
    if (httpd_query_key_value(query, "brightness", val, sizeof(val)) == ESP_OK) {
      int v = atoi(val);
      if (v >= -2 && v <= 2) g_prefBrightness = v;
    }
    if (httpd_query_key_value(query, "contrast", val, sizeof(val)) == ESP_OK) {
      int v = atoi(val);
      if (v >= -2 && v <= 2) g_prefContrast = v;
    }
    if (httpd_query_key_value(query, "saturation", val, sizeof(val)) == ESP_OK) {
      int v = atoi(val);
      if (v >= -2 && v <= 2) g_prefSaturation = v;
    }
    if (httpd_query_key_value(query, "ae_level", val, sizeof(val)) == ESP_OK) {
      int v = atoi(val);
      if (v >= -2 && v <= 2) g_prefAeLevel = v;
    }
    if (httpd_query_key_value(query, "gainceiling", val, sizeof(val)) == ESP_OK) {
      int v = atoi(val);
      if (v >= 0 && v <= 6) g_prefGainCeiling = v;
    }
    if (httpd_query_key_value(query, "hmirror", val, sizeof(val)) == ESP_OK) {
      g_prefHMirror = (atoi(val) != 0) ? 1 : 0;
    }
    if (httpd_query_key_value(query, "vflip", val, sizeof(val)) == ESP_OK) {
      g_prefVFlip = (atoi(val) != 0) ? 1 : 0;
    }
  }

  if (!g_sleeping && g_cameraReady) {
    if (xSemaphoreTake(g_camMutex, pdMS_TO_TICKS(2000)) == pdTRUE) {
      applySensorSettings(esp_camera_sensor_get());
      g_lastActivityMs = millis();
      xSemaphoreGive(g_camMutex);
    }
  }

  return sendStatusJson(req, "200 OK");
}

static esp_err_t captureHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;

  if (g_sleeping || !g_cameraReady) {
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, "{\"error\":\"camera_sleeping\"}", HTTPD_RESP_USE_STRLEN);
  }

  if (xSemaphoreTake(g_camMutex, pdMS_TO_TICKS(3000)) != pdTRUE) {
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, "{\"error\":\"camera_busy\"}", HTTPD_RESP_USE_STRLEN);
  }

  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    xSemaphoreGive(g_camMutex);
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }

  g_lastActivityMs = millis();
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  esp_err_t res = httpd_resp_send(req, (const char *)fb->buf, fb->len);
  esp_camera_fb_return(fb);
  xSemaphoreGive(g_camMutex);
  return res;
}

static esp_err_t streamHandler(httpd_req_t *req) {
  if (!verifyApiKey(req)) return ESP_OK;

  if (g_sleeping || !g_cameraReady) {
    httpd_resp_set_status(req, "503 Service Unavailable");
    httpd_resp_set_type(req, "application/json");
    return httpd_resp_send(req, "{\"error\":\"camera_sleeping\"}", HTTPD_RESP_USE_STRLEN);
  }

  esp_err_t res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  if (res != ESP_OK) return res;
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");

  int sockfd = httpd_req_to_sockfd(req);
  if (sockfd >= 0) {
    int nodelay = 1;
    setsockopt(sockfd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
  }

  g_streaming = true;
  g_streamStopRequested = false;
  g_streamFps = 0.0f;
  char partBuf[128];
  uint32_t fpsCount = 0;
  unsigned long fpsWindowStart = millis();

  while (!g_streamStopRequested && !g_sleeping && g_cameraReady) {
    if (xSemaphoreTake(g_camMutex, pdMS_TO_TICKS(1000)) != pdTRUE) {
      taskYIELD();
      continue;
    }

    if (g_sleeping || !g_cameraReady || g_streamStopRequested) {
      xSemaphoreGive(g_camMutex);
      break;
    }

    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      xSemaphoreGive(g_camMutex);
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }

    size_t jpgLen = fb->len;
    const uint8_t *jpgBuf = fb->buf;

    int hlen = snprintf(partBuf, sizeof(partBuf), STREAM_PART, (unsigned int)jpgLen);
    res = httpd_resp_send_chunk(req, partBuf, hlen);
    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, (const char *)jpgBuf, jpgLen);
    }

    esp_camera_fb_return(fb);
    g_lastActivityMs = millis();
    xSemaphoreGive(g_camMutex);

    if (res != ESP_OK) {
      break;
    }

    fpsCount++;
    unsigned long nowMs = millis();
    unsigned long elapsed = nowMs - fpsWindowStart;
    if (elapsed >= 1000UL) {
      g_streamFps = (fpsCount * 1000.0f) / (float)elapsed;
      fpsCount = 0;
      fpsWindowStart = nowMs;
    }

    taskYIELD();
  }

  g_streamFps = 0.0f;
  g_streaming = false;
  return res;
}

static void startHttpServers() {
  httpd_config_t ctrlConfig = HTTPD_DEFAULT_CONFIG();
  ctrlConfig.server_port = 80;
  ctrlConfig.ctrl_port = 32768;
  ctrlConfig.max_uri_handlers = 8;
  ctrlConfig.lru_purge_enable = true;
  ctrlConfig.core_id = 0;

  if (httpd_start(&g_controlHttpd, &ctrlConfig) == ESP_OK) {
    httpd_uri_t statusUri  = { .uri = "/status",  .method = HTTP_GET,  .handler = statusHandler,  .user_ctx = NULL };
    httpd_uri_t wakeUri    = { .uri = "/wake",    .method = HTTP_POST, .handler = wakeHandler,    .user_ctx = NULL };
    httpd_uri_t sleepUri   = { .uri = "/sleep",   .method = HTTP_POST, .handler = sleepHandler,   .user_ctx = NULL };
    httpd_uri_t ledUri     = { .uri = "/led",     .method = HTTP_POST, .handler = ledHandler,     .user_ctx = NULL };
    httpd_uri_t configUri  = { .uri = "/config",  .method = HTTP_POST, .handler = configHandler,  .user_ctx = NULL };
    httpd_uri_t captureUri = { .uri = "/capture", .method = HTTP_GET,  .handler = captureHandler, .user_ctx = NULL };

    httpd_register_uri_handler(g_controlHttpd, &statusUri);
    httpd_register_uri_handler(g_controlHttpd, &wakeUri);
    httpd_register_uri_handler(g_controlHttpd, &sleepUri);
    httpd_register_uri_handler(g_controlHttpd, &ledUri);
    httpd_register_uri_handler(g_controlHttpd, &configUri);
    httpd_register_uri_handler(g_controlHttpd, &captureUri);
    Serial.println("[HTTP] Control server started on port 80.");
  } else {
    Serial.println("[HTTP] Failed to start control server!");
  }

  httpd_config_t streamConfig = HTTPD_DEFAULT_CONFIG();
  streamConfig.server_port = 81;
  streamConfig.ctrl_port = 32769;
  streamConfig.max_uri_handlers = 2;
  streamConfig.lru_purge_enable = true;
  streamConfig.core_id = 1;
  streamConfig.task_priority = 6;
  streamConfig.stack_size = 6144;

  if (httpd_start(&g_streamHttpd, &streamConfig) == ESP_OK) {
    httpd_uri_t streamUri = { .uri = "/stream", .method = HTTP_GET, .handler = streamHandler, .user_ctx = NULL };
    httpd_register_uri_handler(g_streamHttpd, &streamUri);
    Serial.println("[HTTP] Stream server started on port 81.");
  } else {
    Serial.println("[HTTP] Failed to start stream server!");
  }
}

static String resolveBridgeHost() {
  if (g_cachedBridgeIp.length() > 0) {
    return g_cachedBridgeIp;
  }
  String host = String(RPI_BRIDGE_HOST);
  if (host.endsWith(".local")) {
    String shortName = host.substring(0, host.length() - 6);
    IPAddress mdnsIp = MDNS.queryHost(shortName.c_str(), 1500);
    if (mdnsIp != IPAddress(0, 0, 0, 0)) {
      g_cachedBridgeIp = mdnsIp.toString();
      return g_cachedBridgeIp;
    }
  }
  return host;
}

static void registerWithBridge() {
  if (!WiFi.isConnected() || g_streaming) return;

  String bridgeAddr = resolveBridgeHost();
  String url = String("http://") + bridgeAddr + ":" + String(RPI_BRIDGE_INTERNAL_PORT) + "/internal/register";

  char body[512];
  buildStatusJson(body, sizeof(body));

  WiFiClient client;
  HTTPClient http;
  http.setConnectTimeout(1500);
  http.setTimeout(2000);

  if (http.begin(client, url)) {
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-API-Key", ESP_API_KEY);
    int code = http.POST((uint8_t *)body, strlen(body));
    if (code > 0) {
      Serial.printf("[REG] Bridge %s responded HTTP %d\n", bridgeAddr.c_str(), code);
    } else {
      g_cachedBridgeIp = "";  // Re-resolve mDNS on next non-streaming heartbeat
      Serial.printf("[REG] Bridge %s unreachable (%s)\n", bridgeAddr.c_str(), http.errorToString(code).c_str());
    }
    http.end();
  }
}

static void connectWiFi() {
  Serial.printf("[WIFI] Connecting to %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(MDNS_HOSTNAME);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 20000UL) {
    delay(400);
    Serial.print(".");
  }
  Serial.println();

  if (WiFi.isConnected()) {
    WiFi.setSleep(false);
    esp_wifi_set_max_tx_power(78);
    Serial.printf("[WIFI] Connected! IP: %s, RSSI: %d dBm\n",
                  WiFi.localIP().toString().c_str(),
                  WiFi.RSSI());
    if (!g_mdnsStarted) {
      if (MDNS.begin(MDNS_HOSTNAME)) {
        MDNS.addService("http", "tcp", 80);
        g_mdnsStarted = true;
        Serial.printf("[MDNS] Started as %s.local\n", MDNS_HOSTNAME);
      }
    }
  } else {
    Serial.println("[WIFI] Initial connection timed out; will retry in loop.");
  }
}

void setup() {
  WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0);

  Serial.begin(115200);
  Serial.setDebugOutput(false);
  delay(200);
  Serial.println("\n=== ESP32-CAM Bridge Firmware ===");

  pinMode(FLASH_LED_PIN, OUTPUT);
  digitalWrite(FLASH_LED_PIN, LOW);

  pinMode(STATUS_LED_PIN, OUTPUT);
  digitalWrite(STATUS_LED_PIN, HIGH);  // Off initially

  pinMode(PWDN_GPIO_NUM, OUTPUT);
  digitalWrite(PWDN_GPIO_NUM, HIGH);  // Keep camera powered down on boot

  g_camMutex = xSemaphoreCreateMutex();

  connectWiFi();
  startHttpServers();

  // Start in cool sleep mode until a viewer opens the web UI
  enterSleepMode();
  registerWithBridge();
  g_lastRegisterMs = millis();
}

void loop() {
  unsigned long now = millis();

  if (WiFi.status() != WL_CONNECTED) {
    if (now - g_lastWifiAttemptMs >= WIFI_RETRY_INTERVAL_MS) {
      g_lastWifiAttemptMs = now;
      Serial.println("[WIFI] Reconnecting...");
      WiFi.disconnect(false);
      WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    }
    delay(200);
    return;
  }

  if (!g_mdnsStarted) {
    if (MDNS.begin(MDNS_HOSTNAME)) {
      MDNS.addService("http", "tcp", 80);
      g_mdnsStarted = true;
    }
  }

  // Periodic registration heartbeat only when NOT streaming (avoid 1.5s mDNS/HTTP stalls)
  if (!g_streaming && (now - g_lastRegisterMs >= REGISTER_INTERVAL_MS)) {
    g_lastRegisterMs = now;
    registerWithBridge();
  }

  // Deferred sleep from /sleep HTTP handler so HTTP 200 flushes before CPU/Wi-Fi downshift
  if (g_sleepRequested) {
    g_sleepRequested = false;
    delay(50);
    enterSleepMode();
  }

  // Fail-safe idle watchdog: if camera is awake with no active stream for > 5m30s, sleep anyway
  if (!g_sleeping && !g_streaming && (now - g_lastActivityMs >= FAILSAFE_IDLE_SLEEP_MS)) {
    Serial.println("[WATCHDOG] Fail-safe idle timeout reached; entering sleep mode.");
    enterSleepMode();
  }

  delay(250);
}
