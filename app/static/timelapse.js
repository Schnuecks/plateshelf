// Lightweight browser player for MJPEG-in-AVI timelapses (e.g. Bambu P1/A1).
// Uses the browser's native JPEG decoder (createImageBitmap) with zero dependencies;
// falls back cleanly to the download button if the AVI does not contain MJPEG frames.
(() => {
  const root = document.querySelector("[data-mjpeg-avi]");
  if (!root || typeof createImageBitmap !== "function") return;

  const url = root.dataset.mjpegAvi;
  const playLabel = root.dataset.play || "Play";
  const pauseLabel = root.dataset.pause || "Pause";
  const canvas = root.querySelector(".mjpeg-canvas");
  const controls = root.querySelector(".mjpeg-controls");
  const toggleBtn = root.querySelector("[data-mjpeg-toggle]");
  const seek = root.querySelector("[data-mjpeg-seek]");
  const timeEl = root.querySelector("[data-mjpeg-time]");
  const statusEl = root.querySelector("[data-mjpeg-status]");
  const fallbackEl = root.querySelector("[data-mjpeg-fallback]");
  const ctx = canvas.getContext("2d");

  const fourcc = (view, off) =>
    String.fromCharCode(view.getUint8(off), view.getUint8(off + 1), view.getUint8(off + 2), view.getUint8(off + 3));

  function parseMjpegAvi(buffer) {
    const bytes = new Uint8Array(buffer);
    const view = new DataView(buffer);
    if (bytes.length < 12 || fourcc(view, 0) !== "RIFF" || fourcc(view, 8) !== "AVI ") return null;

    let fps = 24;
    const frames = [];

    function walk(start, end) {
      let pos = start;
      while (pos + 8 <= end) {
        const id = fourcc(view, pos);
        const size = view.getUint32(pos + 4, true);
        const dataStart = pos + 8;
        const dataEnd = Math.min(dataStart + size, end);
        if (id === "LIST" && dataStart + 4 <= dataEnd) {
          walk(dataStart + 4, dataEnd);
        } else if (id === "avih" && size >= 4 && dataStart + 4 <= dataEnd) {
          const us = view.getUint32(dataStart, true);
          if (us > 0) fps = Math.max(1, Math.min(60, 1_000_000 / us));
        } else if (id === "strh" && size >= 28 && dataStart + 28 <= dataEnd && fourcc(view, dataStart) === "vids") {
          const scale = view.getUint32(dataStart + 20, true);
          const rate = view.getUint32(dataStart + 24, true);
          if (scale > 0 && rate > 0) fps = Math.max(1, Math.min(60, rate / scale));
        } else if ((id.endsWith("dc") || id.endsWith("db")) && size > 2 &&
                   bytes[dataStart] === 0xFF && bytes[dataStart + 1] === 0xD8) {
          frames.push(bytes.subarray(dataStart, dataEnd));
        }
        pos = dataStart + size + (size & 1);
      }
    }

    walk(12, bytes.length);
    return frames.length ? { fps, frames } : null;
  }

  const fmtTime = (sec) => {
    const s = Math.max(0, Math.floor(sec));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  };

  function showFallback() {
    statusEl.hidden = true;
    fallbackEl.hidden = false;
  }

  fetch(url)
    .then((r) => (r.ok ? r.arrayBuffer() : Promise.reject(new Error(String(r.status)))))
    .then((buf) => {
      const parsed = parseMjpegAvi(buf);
      if (!parsed) return showFallback();

      const { fps, frames } = parsed;
      let idx = 0;
      let playing = false;
      let timer = 0;
      let drawing = false;
      const totalSec = frames.length / fps;

      seek.max = String(frames.length - 1);
      statusEl.hidden = true;
      canvas.hidden = false;
      controls.hidden = false;

      async function draw(i) {
        if (drawing) return;
        drawing = true;
        try {
          const bmp = await createImageBitmap(new Blob([frames[i]], { type: "image/jpeg" }));
          if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
            canvas.width = bmp.width;
            canvas.height = bmp.height;
          }
          ctx.drawImage(bmp, 0, 0);
          bmp.close();
          seek.value = String(i);
          timeEl.textContent = `${fmtTime(i / fps)} / ${fmtTime(totalSec)}`;
        } catch {
          stop();
          showFallback();
        } finally {
          drawing = false;
        }
      }

      function stop() {
        playing = false;
        if (timer) clearInterval(timer);
        timer = 0;
        toggleBtn.textContent = playLabel;
      }

      function start() {
        if (idx >= frames.length - 1) idx = 0;
        playing = true;
        toggleBtn.textContent = pauseLabel;
        timer = setInterval(() => {
          if (idx + 1 >= frames.length) {
            stop();
            return;
          }
          idx += 1;
          draw(idx);
        }, Math.round(1000 / fps));
      }

      toggleBtn.addEventListener("click", () => (playing ? stop() : start()));
      seek.addEventListener("input", () => {
        idx = Number(seek.value) || 0;
        draw(idx);
      });
      draw(0);
    })
    .catch(showFallback);
})();
