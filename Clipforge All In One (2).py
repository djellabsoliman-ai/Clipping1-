#!/usr/bin/env python3
"""
ClipForge Cloud — OpusClip-style YouTube to Clips Web App
Ready for Hugging Face Spaces (port 7860), Render, and Railway ($PORT).
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from pathlib import Path
from flask import Flask, abort, jsonify, render_template_string, request, send_file

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(exist_ok=True)
COOKIES_FILE = BASE_DIR / "cookies.txt"
SECRET_COOKIES_FILE = Path("/etc/secrets/cookies.txt")
ENV_COOKIES_FILE = Path("/tmp/yt_cookies.txt")

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
]


def resolve_cookies_file():
    env_val = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if env_val:
        normalized = env_val.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.startswith("# Netscape"):
            normalized = "# Netscape HTTP Cookie File\n" + normalized
        ENV_COOKIES_FILE.write_text(normalized + "\n", encoding="utf-8")
        return ENV_COOKIES_FILE
    if SECRET_COOKIES_FILE.exists() and SECRET_COOKIES_FILE.stat().st_size > 0:
        return SECRET_COOKIES_FILE
    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0:
        return COOKIES_FILE
    return None


def ytdlp_strategies():
    """Return ordered fallback yt-dlp flag lists to handle YouTube blocks on cloud IPs."""
    cf = resolve_cookies_file()
    cookie_args = ["--cookies", str(cf)] if cf else []
    base = [
        "yt-dlp",
        "--no-playlist",
        "--no-check-certificates",
        "--geo-bypass",
        "--force-ipv4",
        "--socket-timeout", "20",
        "--retries", "3",
    ]
    return [
        base + cookie_args + ["--extractor-args", "youtube:player_client=tv,web", "--user-agent", USER_AGENTS[0]],
        base + cookie_args + ["--extractor-args", "youtube:player_client=android,ios", "--user-agent", USER_AGENTS[1]],
        base + ["--extractor-args", "youtube:player_client=mweb,web_creator", "--user-agent", USER_AGENTS[2]],
    ]


def ytdlp_base_args():
    return ytdlp_strategies()[0]


def cleanup_old_jobs():
    while True:
        time.sleep(600)
        now = time.time()
        expired = []
        with jobs_lock:
            for jid, info in list(jobs.items()):
                if now - info.get("created_at", now) > JOB_TTL_SECONDS:
                    expired.append(jid)
                    del jobs[jid]
        for jid in expired:
            shutil.rmtree(DOWNLOADS_DIR / jid, ignore_errors=True)


threading.Thread(target=cleanup_old_jobs, daemon=True).start()


def run_job(job_id: str, url: str, clips: list, vertical_crop: bool, quality: str):
    job_dir = DOWNLOADS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    if quality == "best":
        fmt = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b"
    else:
        fmt = f"bv*[height<={quality}][ext=mp4]+ba[ext=m4a]/b[height<={quality}][ext=mp4]/b"

    results = []
    total = len(clips)

    for idx, clip in enumerate(clips, start=1):
        start_s = max(0, int(clip["start"]))
        end_s = max(start_s + 1, int(clip["end"]))
        title = (clip.get("title") or f"clip_{idx}").strip()
        filename = f"clip_{idx:02d}_{slugify(title)}.mp4"
        out_path = job_dir / filename

        with jobs_lock:
            jobs[job_id]["current"] = idx
            jobs[job_id]["message"] = f"جاري إنشاء الكليب {idx} من {total}..."

        cmd = ytdlp_base_args() + [
            "-f", fmt,
            "--download-sections", f"*{fmt_time(start_s)}-{fmt_time(end_s)}",
            "--force-keyframes-at-cuts",
            "--merge-output-format", "mp4",
        ]
        if vertical_crop:
            cmd += ["--postprocessor-args", "ffmpeg:-vf crop='min(iw,ih*9/16)':ih"]
        cmd += ["-o", str(out_path), url]

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if proc.returncode != 0 or not out_path.exists():
                err = (proc.stderr or proc.stdout or "خطأ غير معروف")[-280:]
                with jobs_lock:
                    jobs[job_id]["status"] = "error"
                    jobs[job_id]["error"] = f"فشل قص الكليب {idx}: {err}"
                return

            size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
            results.append({
                "index": idx,
                "title": title,
                "filename": filename,
                "start": start_s,
                "end": end_s,
                "duration": end_s - start_s,
                "size_mb": size_mb,
                "download_url": f"/api/download/{job_id}/{filename}",
                "preview_url": f"/api/preview/{job_id}/{filename}",
            })
            with jobs_lock:
                jobs[job_id]["clips"] = list(results)
        except Exception as exc:
            with jobs_lock:
                jobs[job_id]["status"] = "error"
                jobs[job_id]["error"] = str(exc)
            return

    zip_path = job_dir / "all_clips.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for r in results:
            zf.write(job_dir / r["filename"], arcname=r["filename"])

    with jobs_lock:
        jobs[job_id]["status"] = "done"
        jobs[job_id]["message"] = f"تم تجهيز {total} كليبس بنجاح!"
        jobs[job_id]["zip_url"] = f"/api/download-zip/{job_id}"


@app.route("/")
def index():
    return render_template_string(HTML_PAGE)


@app.route("/api/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/api/info", methods=["POST"])
def api_info():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "ألصق رابط فيديو يوتيوب صحيح."}), 400

    last_err = ""
    for strategy in ytdlp_strategies():
        cmd = strategy + ["-J", url]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
            if proc.returncode == 0 and proc.stdout.strip():
                info = json.loads(proc.stdout)
                return jsonify({
                    "id": info.get("id"),
                    "title": info.get("title") or "YouTube Video",
                    "duration": int(info.get("duration") or 60),
                    "thumbnail": info.get("thumbnail") or "",
                    "uploader": info.get("uploader") or "",
                })
            last_err = (proc.stderr or proc.stdout or "")[-220:]
        except subprocess.TimeoutExpired:
            last_err = "انتهت المهلة أثناء الاتصال بيوتيوب."
        except Exception as exc:
            last_err = str(exc)

    cookies_status = "موجودة" if resolve_cookies_file() else "غير موجودة"
    return jsonify({
        "error": f"تعذر قراءة الفيديو من يوتيوب بعد 3 محاولات (الكوكيز: {cookies_status}). {last_err}"
    }), 400


@app.route("/api/clip", methods=["POST"])
def api_clip():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    clips = data.get("clips") or []
    vertical_crop = bool(data.get("vertical_crop", True))
    quality = str(data.get("quality", "720"))

    if not url or not clips:
        return jsonify({"error": "الرابط أو قائمة الكليبس فارغة."}), 400

    job_id = uuid.uuid4().hex[:10]
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "created_at": time.time(),
            "status": "running",
            "total": len(clips),
            "current": 0,
            "message": "جاري التحضير...",
            "clips": [],
            "zip_url": None,
            "error": None,
        }

    threading.Thread(
        target=run_job,
        args=(job_id, url, clips, vertical_crop, quality),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def api_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "المهمة غير موجودة أو انتهت صلاحيتها."}), 404
    return jsonify(job)


@app.route("/api/download/<job_id>/<filename>")
def api_download(job_id, filename):
    safe = os.path.basename(filename)
    path = DOWNLOADS_DIR / os.path.basename(job_id) / safe
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=safe)


@app.route("/api/preview/<job_id>/<filename>")
def api_preview(job_id, filename):
    safe = os.path.basename(filename)
    path = DOWNLOADS_DIR / os.path.basename(job_id) / safe
    if not path.exists():
        abort(404)
    return send_file(path, mimetype="video/mp4")


@app.route("/api/download-zip/<job_id>")
def api_download_zip(job_id):
    path = DOWNLOADS_DIR / os.path.basename(job_id) / "all_clips.zip"
    if not path.exists():
        abort(404)
    return send_file(path, as_attachment=True, download_name=f"clipforge_{job_id}.zip")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 7860))
    app.run(host="0.0.0.0", port=port, debug=False)


HTML_PAGE = r"""
<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <title>ClipForge — حول فيديوهات يوتيوب إلى كليبس</title>
  <script src="https://cdn.tailwindcss.com/3.4.17"></script>
  <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800&display=swap" rel="stylesheet" />
  <style>
    body {
      font-family: 'Cairo', system-ui, sans-serif;
      background: radial-gradient(circle at top, #1f1224 0%, #09090b 48%);
      color: #f4f4f5;
      min-height: 100vh;
    }
    .ltr { direction: ltr; unicode-bidi: isolate; }
  </style>
</head>
<body class="antialiased pb-14">
  <div class="max-w-lg sm:max-w-3xl mx-auto px-4 pt-8 space-y-6">

    <!-- Hero Brand Header (OpusClip Style) -->
    <header class="text-center space-y-3">
      <div class="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-rose-500/15 border border-rose-500/30 text-xs font-semibold text-rose-300">
        <span class="w-2 h-2 rounded-full bg-rose-400 animate-pulse"></span>
        <span>Reels • Shorts • TikTok</span>
      </div>
      <h1 class="text-3xl sm:text-4xl font-extrabold tracking-tight text-white">
        حوّل أي فيديو يوتيوب إلى <span class="text-transparent bg-clip-text bg-gradient-to-l from-rose-400 to-orange-400">كليبس جاهزة</span>
      </h1>
      <p class="text-sm text-zinc-400 max-w-md mx-auto">
        ألصق رابط يوتيوب، اختر مدة الكليب والمقاس العمودي، وحمّل فيديوهات MP4 مباشرة لهاتفك بدون علامة مائية.
      </p>
    </header>

    <!-- Main Input Card -->
    <section class="bg-zinc-900/90 border border-zinc-800 rounded-3xl p-4 sm:p-6 shadow-2xl space-y-4">
      <div class="flex flex-col sm:flex-row gap-3">
        <input id="url-input" type="url" inputmode="url"
          placeholder="https://www.youtube.com/watch?v=..."
          class="flex-1 h-13 py-3.5 px-4 rounded-2xl bg-zinc-950 border border-zinc-700/80 focus:border-rose-500 focus:ring-2 focus:ring-rose-500/20 outline-none text-sm text-white placeholder-zinc-500 ltr text-left" />
        <button id="fetch-btn"
          class="py-3.5 px-6 rounded-2xl bg-gradient-to-l from-rose-600 to-orange-500 hover:from-rose-500 hover:to-orange-400 font-extrabold text-sm text-white shadow-lg shadow-rose-600/25 transition active:scale-95 cursor-pointer shrink-0">
          احصل على الكليبس
        </button>
      </div>

      <div id="error-box" class="hidden p-3.5 rounded-2xl bg-rose-500/15 border border-rose-500/30 text-xs text-rose-200 leading-relaxed"></div>

      <!-- Loaded Video Preview -->
      <div id="video-card" class="hidden space-y-4 pt-2 border-t border-zinc-800">
        <div class="flex gap-3 items-center bg-zinc-950/90 border border-zinc-800 rounded-2xl p-2.5">
          <img id="video-thumb" src="" alt="" class="w-28 sm:w-36 aspect-video object-cover rounded-xl shrink-0" />
          <div class="min-w-0 flex-1 space-y-1">
            <h2 id="video-title" class="text-xs sm:text-sm font-bold text-white line-clamp-2"></h2>
            <p id="video-meta" class="text-[11px] text-zinc-400"></p>
          </div>
        </div>

        <!-- Settings Grid -->
        <div class="grid grid-cols-3 gap-2.5">
          <div>
            <label class="block text-[11px] text-zinc-400 mb-1">المدة</label>
            <select id="clip-len" class="w-full h-11 px-2.5 rounded-xl bg-zinc-950 border border-zinc-800 text-xs font-bold text-white outline-none">
              <option value="15">15 ثانية</option>
              <option value="30">30 ثانية</option>
              <option value="45" selected>45 ثانية</option>
              <option value="59">59 ثانية</option>
            </select>
          </div>
          <div>
            <label class="block text-[11px] text-zinc-400 mb-1">العدد</label>
            <select id="max-clips" class="w-full h-11 px-2.5 rounded-xl bg-zinc-950 border border-zinc-800 text-xs font-bold text-white outline-none">
              <option value="3">3 كليبس</option>
              <option value="5" selected>5 كليبس</option>
              <option value="8">8 كليبس</option>
              <option value="12">12 كليب</option>
            </select>
          </div>
          <div>
            <label class="block text-[11px] text-zinc-400 mb-1">الجودة</label>
            <select id="quality" class="w-full h-11 px-2.5 rounded-xl bg-zinc-950 border border-zinc-800 text-xs font-bold text-white outline-none">
              <option value="720" selected>720p</option>
              <option value="1080">1080p</option>
              <option value="best">أعلى جودة</option>
            </select>
          </div>
        </div>

        <label class="flex items-center justify-between bg-zinc-950/70 border border-zinc-800 px-3.5 py-2.5 rounded-xl cursor-pointer select-none">
          <span class="text-xs font-semibold text-zinc-200">قص عمودي 9:16 (مناسب للـ Reels و Shorts)</span>
          <input id="vertical-crop" type="checkbox" checked class="w-4 h-4 accent-rose-500" />
        </label>

        <button id="generate-btn"
          class="w-full py-3.5 rounded-2xl bg-gradient-to-l from-emerald-600 to-teal-500 hover:from-emerald-500 hover:to-teal-400 font-extrabold text-sm text-white shadow-lg shadow-emerald-600/20 transition active:scale-95 cursor-pointer">
          اصنع الكليبس الآن وابدأ التحميل
        </button>
      </div>
    </section>

    <!-- Progress & Generated Clips -->
    <section id="progress-card" class="hidden space-y-4">
      <div class="bg-zinc-900/90 border border-zinc-800 rounded-3xl p-4 sm:p-5 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 id="progress-title" class="text-sm font-bold text-white">جاري القص...</h3>
            <p id="progress-msg" class="text-xs text-zinc-400"></p>
          </div>
          <a id="zip-btn" href="#"
            class="hidden px-4 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-xs font-extrabold text-white transition">
            تحميل الكل (ZIP)
          </a>
        </div>
        <div class="w-full h-2.5 bg-zinc-950 rounded-full overflow-hidden border border-zinc-800">
          <div id="progress-bar" class="h-full bg-gradient-to-l from-rose-500 to-orange-400 transition-all duration-300" style="width: 5%"></div>
        </div>
      </div>

      <div id="results-grid" class="grid grid-cols-1 sm:grid-cols-2 gap-4"></div>
    </section>

  </div>

  <script>
    const $ = (id) => document.getElementById(id);
    let currentVideo = null;
    let pollTimer = null;

    function fmt(sec) {
      const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
      return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
    }

    function showError(msg) {
      const box = $('error-box');
      if (!msg) { box.classList.add('hidden'); return; }
      box.textContent = msg;
      box.classList.remove('hidden');
    }

    $('fetch-btn').addEventListener('click', async () => {
      showError('');
      const url = $('url-input').value.trim();
      if (!url) return showError('ألصق رابط فيديو يوتيوب أولاً.');
      $('fetch-btn').disabled = true;
      $('fetch-btn').textContent = 'جاري الفحص...';
      try {
        const res = await fetch('/api/info', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'تعذر جلب الفيديو');
        currentVideo = { ...data, url };
        $('video-thumb').src = data.thumbnail;
        $('video-title').textContent = data.title;
        $('video-meta').textContent = `${data.uploader || 'YouTube'} • المدة: ${fmt(data.duration)}`;
        $('video-card').classList.remove('hidden');
      } catch (e) {
        showError(e.message);
      } finally {
        $('fetch-btn').disabled = false;
        $('fetch-btn').textContent = 'احصل على الكليبس';
      }
    });

    $('generate-btn').addEventListener('click', async () => {
      if (!currentVideo) return;
      showError('');
      const chunk = Number($('clip-len').value) || 45;
      const maxClips = Number($('max-clips').value) || 5;
      const clips = [];
      let cursor = 0, idx = 1;
      while (cursor < currentVideo.duration && idx <= maxClips) {
        const end = Math.min(currentVideo.duration, cursor + chunk);
        if (end - cursor < 3) break;
        clips.push({ title: `part_${idx}`, start: cursor, end });
        cursor = end;
        idx++;
      }
      if (!clips.length) return showError('مدة الفيديو قصيرة جداً.');

      $('progress-card').classList.remove('hidden');
      $('results-grid').innerHTML = '';
      $('zip-btn').classList.add('hidden');
      $('progress-bar').style.width = '5%';
      $('progress-title').textContent = 'جاري تجهيز الكليبس...';
      $('generate-btn').disabled = true;

      try {
        const res = await fetch('/api/clip', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url: currentVideo.url,
            clips,
            vertical_crop: $('vertical-crop').checked,
            quality: $('quality').value,
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'فشل بدء التقطيع');
        pollStatus(data.job_id);
      } catch (e) {
        showError(e.message);
        $('generate-btn').disabled = false;
      }
    });

    function pollStatus(jobId) {
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        try {
          const res = await fetch(`/api/status/${jobId}`);
          const job = await res.json();
          $('progress-msg').textContent = job.message || '';
          const pct = job.status === 'done' ? 100 : Math.max(8, Math.round((job.current / Math.max(1, job.total)) * 100));
          $('progress-bar').style.width = pct + '%';

          if (job.clips && job.clips.length) {
            $('results-grid').innerHTML = job.clips.map(c => `
              <article class="bg-zinc-900 border border-zinc-800 rounded-2xl overflow-hidden flex flex-col shadow-xl">
                <video src="${c.preview_url}" controls playsinline class="w-full max-h-80 bg-black"></video>
                <div class="p-3.5 flex items-center justify-between gap-2">
                  <div class="min-w-0">
                    <div class="text-xs font-extrabold text-white truncate">كليب #${c.index}</div>
                    <div class="text-[11px] text-zinc-400 ltr">${fmt(c.start)} → ${fmt(c.end)} • ${c.size_mb} MB</div>
                  </div>
                  <a href="${c.download_url}" class="px-4 py-2 rounded-xl bg-rose-600 hover:bg-rose-500 text-xs font-extrabold text-white shrink-0">
                    تحميل MP4
                  </a>
                </div>
              </article>
            `).join('');
          }

          if (job.status === 'done') {
            clearInterval(pollTimer);
            $('progress-title').textContent = 'كل الكليبس جاهزة للتحميل!';
            $('zip-btn').href = job.zip_url;
            $('zip-btn').classList.remove('hidden');
            $('generate-btn').disabled = false;
          } else if (job.status === 'error') {
            clearInterval(pollTimer);
            showError(job.error || 'حدث خطأ أثناء العملية');
            $('generate-btn').disabled = false;
          }
        } catch (e) { /* keep polling */ }
      }, 1500);
    }
  </script>
</body>
</html>

"""