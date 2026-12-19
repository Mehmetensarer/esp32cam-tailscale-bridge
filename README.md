# ESP32-CAM + Raspberry Pi 4 Tailscale Güvenli Köprü

ESP32-CAM modülünden Raspberry Pi 4 köprüsü ve Tailscale üzerinden şifreli, düşük gecikmeli canlı MJPEG video izleme sistemi.

- `esp32cam_firmware/esp32cam_bridge/` → AI-Thinker ESP32-CAM (`ESP-32S`, OV2640, PSRAM) Arduino yazılımı
- `rpi4_bridge/` → Raspberry Pi 4 üzerinde çalışan kimlik doğrulamalı web arayüzü, MJPEG dağıtıcı ve 5 dakika otomatik uyku yöneticisi
- `deploy_to_rpi4.ps1` → Windows'tan RPi 4'e tek komutla dosya aktarım scripti

---

## 1. Mimari ve Çalışma Prensibi

```text
[Tarayıcı / Telefon (İnternet)]
        │  HTTPS (Tailscale Funnel veya Tailscale Serve)
        ▼
[Raspberry Pi 4 : 127.0.0.1:8080]  <-- Giriş koruması (scrypt + rate-limit + HttpOnly çerez + CSRF)
        │
        │  Yerel Wi-Fi (LAN) — X-API-Key korumalı HTTP
        ▼
[ESP32-CAM (Port 80 Kontrol / Port 81 Akış)]
```

### Isınma Koruması (5 Dakika Boşta Kalınca Uyku)
1. ESP32-CAM açılışta **uyku modunda** başlar (kamera sensörü kapalı, `80 MHz`, Wi-Fi Modem Sleep).
2. Web arayüzü açıldığında RPi 4 otomatik olarak `POST /wake` gönderir; ESP32-CAM `240 MHz`'e geçer, `PWDN` pinini açar ve **1–2 saniye içinde** yayına başlar.
3. İzleyici sayısı `0` olduğunda RPi 4 üst akışı anında durdurur ve **5 dakikalık (300 sn)** geri sayım başlatır.
4. 5 dakika içinde tekrar bağlantı gelirse yayın kesintisiz devam eder; süre dolarsa RPi 4 `POST /sleep` gönderir ve ESP32-CAM kamerayı kapatarak (`esp_camera_deinit()` + `PWDN=HIGH`) düşük güç uyku moduna geçer.
5. RPi 4 ile bağlantı kopsa bile ESP32-CAM üzerindeki **5 dk 30 sn fail-safe sayaç** kamerayı otomatik uyutur.

### Yüksek FPS ve Düşük Gecikme Optimizasyonları
- **ESP32-CAM:** `fb_count=3`, `CAMERA_GRAB_LATEST`, `Core 1` üzerinde ayrılmış akış sunucusu (Port 81), `TCP_NODELAY`, tek tamponlu multipart başlık gönderimi ve `vTaskDelay` olmadan `taskYIELD()` tabanlı döngü.
- **RPi 4 Köprü:** Tek üst akıştan çoklu izleyiciye fan-out (`maxsize=1` gecikmesiz kuyruk), `TCP_NODELAY`, canlı FPS göstergesi ve web arayüzünden OV2640 sensör ayarları (çözünürlük, JPEG kalitesi, kontrast, parlaklık, doygunluk, pozlama, ISO tavanı, yatay/dikey çevirme).

---

## 2. USB-TTL ↔ ESP32-CAM Kablo Bağlantısı (MB Altlıksız)

1. **Mantık seviyesi (Jumper kontrolü):** USB-TTL üzerinde `VCC` ile `3V3` arasında jumper varsa **VCC–3V3** tarafına takın (TX/RX sinyalleri 3.3V olmalıdır).
2. **Besleme mutlaka 5V pininden verilmeli:** ESP32-CAM'in `5V` pini dahili voltaj regülatörünü besler ve Wi-Fi + kamera akım ihtiyacını karşılar.

| USB-TTL Pini | ESP32-CAM Pini | Açıklama |
|---|---|---|
| `5V` | `5V` | Güç beslemesi |
| `GND` | `GND` | Ortak toprak |
| `TXD` | `U0R` (`GPIO3` / `RX`) | Çapraz bağlantı |
| `RXD` | `U0T` (`GPIO1` / `TX`) | Çapraz bağlantı |
| — | `IO0` ↔ `GND` | **Yalnızca kod yüklerken** kısa devre |

### Kod Yükleme Adımları
1. Bağlantıları yapın ve `IO0` ile `GND` pinlerini birbirine bağlayın.
2. Arduino IDE'de `Upload` butonuna basın; `Connecting........_____.....` görüldüğünde `RST` butonuna 1 kez basıp bırakın.
3. `Done uploading` mesajından sonra **`IO0` ↔ `GND` kablosunu sökün** ve `RST` butonuna basın.
4. Serial Monitor (`115200 baud`) üzerinden Wi-Fi bağlantısını ve yerel IP adresini doğrulayabilirsiniz.

---

## 3. Arduino IDE Ayarları ve Gizli Bilgiler

1. `esp32cam_firmware/esp32cam_bridge/secrets.h.example` dosyasını aynı klasöre `secrets.h` adıyla kopyalayın ve şu alanları doldurun:
   - `WIFI_SSID` → `YOUR_WIFI_SSID`
   - `WIFI_PASSWORD` → `YOUR_WIFI_PASSWORD`
   - `ESP_API_KEY` → RPi 4 köprüsü ile paylaşılan 64 karakterlik hex anahtar
2. **File → Preferences** → *Additional boards manager URLs* alanına ekleyin:
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
3. **Tools → Board → Boards Manager** üzerinden `esp32` (Espressif Systems) paketini kurun.
4. [esp32cam_bridge.ino](esp32cam_firmware/esp32cam_bridge/esp32cam_bridge.ino) dosyasını açıp **Tools** ayarlarını yapın:
   - **Board:** `AI Thinker ESP32-CAM`
   - **CPU Frequency:** `240MHz (WiFi/BT)`
   - **Flash Frequency:** `80MHz`
   - **Flash Mode:** `QIO`
   - **Partition Scheme:** `Huge APP (3MB No OTA/1MB SPIFFS)`
   - **Upload Speed:** `115200`
   - **Port:** USB-TTL `COMx` portu

---

## 4. Raspberry Pi 4 Kurulumu

1. **Raspberry Pi Imager** ile `Raspberry Pi OS Lite (64-bit)` yazdırın ve özelleştirme ayarlarını yapın:
   - **Hostname:** `rpi4-espcam` (ESP32-CAM varsayılan olarak `rpi4-espcam.local` adresini arar)
   - **Username & Password:** örn. `pi` ve güçlü bir parola
   - **Configure wireless LAN:**
     - SSID: `<YOUR_WIFI_SSID>`
     - Password: `<YOUR_WIFI_PASSWORD>`
     - Country: `TR`
   - **Services:** **Enable SSH**
2. SD kartı RPi 4'e takıp 5V 3A Type-C adaptörle çalıştırın.
3. Windows PowerShell üzerinden dosyaları aktarıp kurulumu başlatın:
   ```powershell
   .\deploy_to_rpi4.ps1 -PiUser pi -PiHost rpi4-espcam.local -Mode funnel
   ssh -t pi@rpi4-espcam.local "~/espcam-bridge/setup_rpi4.sh --mode funnel"
   ```
4. Kurulum sırasında web arayüzü kullanıcı adı/parolası belirlenir ve Tailscale oturumu onaylanır.

> **Not:** `secrets.h`, `.env`, `.env.seed` ve TLS sertifika/anahtar dosyaları `.gitignore` ile sürüm kontrolü dışında tutulur.

---

## 5. Tailscale Serve vs Tailscale Funnel

| Özellik | `serve` | `funnel` |
|---|---|---|
| Erişim | Yalnızca aynı Tailscale ağındaki cihazlar | Tailscale olmayan cihazlardan da HTTPS linki ile |
| Ağ güvenliği | WireGuard + Web şifre girişi | TLS + Web şifre girişi |
| Uygulama güvenliği | scrypt parola özeti, HttpOnly/SameSite=Strict çerez, CSRF, rate-limit ve kilitleme | scrypt parola özeti, HttpOnly/SameSite=Strict çerez, CSRF, rate-limit ve kilitleme |

Mod geçişi:
```bash
# Yalnızca Tailscale cihazlarına açmak için:
~/espcam-bridge/setup_rpi4.sh --mode serve --switch-only

# İnternete açık HTTPS + şifreli girişe geçmek için:
~/espcam-bridge/setup_rpi4.sh --mode funnel --switch-only
```

---

## 6. Testler

Python sanal ortamı aktifken entegrasyon testlerini çalıştırmak için:

```bash
pytest rpi4_bridge/tests/test_bridge.py
```

---

## Not: Yerel Ağda mDNS (`.local`) Engellenirse
Bazı ağlar cihazlar arası mDNS paketlerini engelleyebilir. Serial Monitor'de `Bridge rpi4-espcam.local unreachable` hatası görürseniz RPi 4'ün yerel IP adresini (`hostname -I`) öğrenin ve `secrets.h` içindeki `RPI_BRIDGE_HOST` değerini bu IP adresiyle güncelleyip yeniden yükleyin.
