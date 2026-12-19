(function () {
  "use strict";

  const streamImg = document.getElementById("cam-stream");
  const overlay = document.getElementById("video-overlay");
  const overlayText = document.getElementById("overlay-text");
  const statePill = document.getElementById("state-pill");

  const btnReconnect = document.getElementById("btn-reconnect");
  const btnFlash = document.getElementById("btn-flash");
  const btnSleep = document.getElementById("btn-sleep");
  const btnWake = document.getElementById("btn-wake");
  const selFramesize = document.getElementById("sel-framesize");
  const selQuality = document.getElementById("sel-quality");
  const selContrast = document.getElementById("sel-contrast");
  const selBrightness = document.getElementById("sel-brightness");
  const selSaturation = document.getElementById("sel-saturation");
  const selAe = document.getElementById("sel-ae");
  const selGain = document.getElementById("sel-gain");
  const btnHMirror = document.getElementById("btn-hmirror");
  const btnVFlip = document.getElementById("btn-vflip");

  const valFps = document.getElementById("val-fps");
  const valViewers = document.getElementById("val-viewers");
  const valRssi = document.getElementById("val-rssi");
  const valIp = document.getElementById("val-ip");
  const valSleepInfo = document.getElementById("val-sleep-info");

  let flashState = false;
  let hmirrorState = 0;
  let vflipState = 0;
  let streamActive = false;

  function showOverlay(msg) {
    overlayText.textContent = msg;
    overlay.classList.remove("hidden");
  }

  function hideOverlay() {
    overlay.classList.add("hidden");
  }

  function startStream() {
    streamActive = true;
    showOverlay("Kamera uyandırılıyor ve akış başlatılıyor...");
    streamImg.src = "/stream?t=" + Date.now();
  }

  function stopStreamView() {
    streamActive = false;
    streamImg.removeAttribute("src");
  }

  streamImg.addEventListener("load", function () {
    if (streamActive) {
      hideOverlay();
    }
  });

  streamImg.addEventListener("error", function () {
    if (streamActive) {
      showOverlay("Kamera akışı bekliyor veya uyku modunda. Yeniden bağlanabilirsiniz.");
    }
  });

  async function apiPost(url, payload) {
    const resp = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "fetch"
      },
      body: payload ? JSON.stringify(payload) : "{}"
    });
    if (resp.status === 401) {
      window.location.href = "/login";
      return null;
    }
    return resp.json();
  }

  function updateStatusUI(st) {
    if (!st) return;

    valFps.textContent = typeof st.fps === "number" ? st.fps + " FPS" : "0 FPS";
    valViewers.textContent = String(st.viewers ?? 0);
    valRssi.textContent = st.rssi !== null && st.rssi !== undefined ? st.rssi + " dBm" : "-";
    valIp.textContent = st.esp_ip || "Bekleniyor";

    flashState = Boolean(st.flash);
    btnFlash.textContent = flashState ? "Flaş LED: Açık" : "Flaş LED: Kapalı";

    if (st.framesize && ["qvga", "cif", "hvga", "vga", "svga"].includes(st.framesize)) {
      selFramesize.value = st.framesize;
    }
    if (typeof st.quality === "number") {
      if (st.quality >= 24) selQuality.value = "26";
      else if (st.quality >= 18) selQuality.value = "20";
      else if (st.quality >= 13) selQuality.value = "15";
      else selQuality.value = "10";
    }
    if (typeof st.contrast === "number") selContrast.value = String(st.contrast);
    if (typeof st.brightness === "number") selBrightness.value = String(st.brightness);
    if (typeof st.saturation === "number") selSaturation.value = String(st.saturation);
    if (typeof st.ae_level === "number") selAe.value = String(st.ae_level);
    if (typeof st.gainceiling === "number") selGain.value = String(st.gainceiling);
    if (typeof st.hmirror === "number") {
      hmirrorState = st.hmirror ? 1 : 0;
      btnHMirror.textContent = hmirrorState ? "Yatay Ayna: Açık" : "Yatay Ayna: Kapalı";
    }
    if (typeof st.vflip === "number") {
      vflipState = st.vflip ? 1 : 0;
      btnVFlip.textContent = vflipState ? "Dikey Çevir: Açık" : "Dikey Çevir: Kapalı";
    }

    statePill.className = "pill";
    if (!st.esp_ip) {
      statePill.classList.add("pill-off");
      statePill.textContent = "ESP32 Kayıt Bekleniyor";
      valSleepInfo.textContent = "ESP32 henüz ağa bağlanmadı";
    } else if (st.sleeping) {
      statePill.classList.add("pill-sleep");
      statePill.textContent = "Uyku Modunda (Serin)";
      valSleepInfo.textContent = "Kamera kapalı (80 MHz Modem Sleep)";
    } else if (st.streaming) {
      statePill.classList.add("pill-live");
      statePill.textContent = "Canlı Yayın";
      valSleepInfo.textContent = "Çıkıştan 5 dk sonra uyku";
    } else {
      statePill.classList.add("pill-warn");
      statePill.textContent = "Hazır / Beklemede";
      if (typeof st.idle_countdown_s === "number") {
        valSleepInfo.textContent = st.idle_countdown_s + " sn sonra uyku";
      } else {
        valSleepInfo.textContent = "5 dk boşta kalınca uyku";
      }
    }
  }

  async function pollStatus() {
    try {
      const resp = await fetch("/api/status", { cache: "no-store" });
      if (resp.status === 401) {
        window.location.href = "/login";
        return;
      }
      if (resp.ok) {
        const data = await resp.json();
        updateStatusUI(data);
      }
    } catch (_err) {
      statePill.className = "pill pill-off";
      statePill.textContent = "Köprü Bağlantısı Yok";
    }
  }

  btnReconnect.addEventListener("click", function () {
    startStream();
  });

  btnWake.addEventListener("click", async function () {
    btnWake.disabled = true;
    try {
      const data = await apiPost("/api/wake");
      updateStatusUI(data);
      startStream();
    } finally {
      btnWake.disabled = false;
    }
  });

  btnSleep.addEventListener("click", async function () {
    btnSleep.disabled = true;
    try {
      stopStreamView();
      const data = await apiPost("/api/sleep");
      updateStatusUI(data);
      showOverlay("Kamera uyku moduna alındı (ısınma koruması aktif).");
    } finally {
      btnSleep.disabled = false;
    }
  });

  btnFlash.addEventListener("click", async function () {
    btnFlash.disabled = true;
    try {
      const data = await apiPost("/api/led", { on: !flashState });
      updateStatusUI(data);
    } finally {
      btnFlash.disabled = false;
    }
  });

  selFramesize.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { framesize: selFramesize.value });
    updateStatusUI(data);
  });

  selQuality.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { quality: Number(selQuality.value) });
    updateStatusUI(data);
  });

  selContrast.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { contrast: Number(selContrast.value) });
    updateStatusUI(data);
  });

  selBrightness.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { brightness: Number(selBrightness.value) });
    updateStatusUI(data);
  });

  selSaturation.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { saturation: Number(selSaturation.value) });
    updateStatusUI(data);
  });

  selAe.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { ae_level: Number(selAe.value) });
    updateStatusUI(data);
  });

  selGain.addEventListener("change", async function () {
    const data = await apiPost("/api/config", { gainceiling: Number(selGain.value) });
    updateStatusUI(data);
  });

  btnHMirror.addEventListener("click", async function () {
    const data = await apiPost("/api/config", { hmirror: hmirrorState ? 0 : 1 });
    updateStatusUI(data);
  });

  btnVFlip.addEventListener("click", async function () {
    const data = await apiPost("/api/config", { vflip: vflipState ? 0 : 1 });
    updateStatusUI(data);
  });

  window.addEventListener("pagehide", function () {
    stopStreamView();
  });

  startStream();
  pollStatus();
  window.setInterval(pollStatus, 5000);
})();
