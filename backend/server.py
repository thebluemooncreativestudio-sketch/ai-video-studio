import asyncio
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

import edge_tts
from flask import Flask, jsonify, request, send_file
from youtube_transcript_api import YouTubeTranscriptApi

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.abspath(os.path.join(BASE_DIR, '../frontend'))

DEFAULT_UPLOAD_FOLDER = os.path.abspath(os.path.join(BASE_DIR, '../upload'))
try:
    os.makedirs(DEFAULT_UPLOAD_FOLDER, exist_ok=True)
    test_file = os.path.join(DEFAULT_UPLOAD_FOLDER, '.write_test')
    with open(test_file, 'w') as f:
        f.write('ok')
    os.remove(test_file)
    UPLOAD_FOLDER = DEFAULT_UPLOAD_FOLDER
except Exception:
    UPLOAD_FOLDER = os.path.join(tempfile.gettempdir(), 'ai_video_studio_upload')

TEMP_FOLDER = os.path.join(UPLOAD_FOLDER, 'temp')
PROJECTS_FOLDER = os.path.join(UPLOAD_FOLDER, 'projects')
TRIMMED_DIR = os.path.join(UPLOAD_FOLDER, 'trimmed')

for folder_path in (UPLOAD_FOLDER, TEMP_FOLDER, PROJECTS_FOLDER, TRIMMED_DIR):
    os.makedirs(folder_path, exist_ok=True)

app = Flask(__name__, static_folder=FRONTEND_DIR, static_url_path='/')
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024 * 1024  # 2GB max upload


@app.after_request
def add_header(response):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return response


SUCCESS_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <style>
        body {{ margin: 0; color: white; font-family: Arial; text-align: center; padding-top: 30px; overflow-x: hidden; background: #000; }}
        #bg-video {{ position: fixed; top: 0; left: 0; width: 100vw; height: 100vh; z-index: -10; object-fit: cover; filter: brightness(0.35); }}
        .content-box {{ margin: 20px auto; max-width: 700px; background: rgba(15,15,15,0.75); padding: 15px; border-radius: 10px; box-shadow: 0 4px 20px rgba(0,210,255,0.3); backdrop-filter: blur(15px); border: 1px solid rgba(0,210,255,0.2); position: relative; z-index: 1; }}
        h1 {{ color: #00d2ff; text-shadow: 0 0 15px rgba(0,210,255,0.6); position: relative; z-index: 1;}}
        .download-btn {{ background:linear-gradient(90deg, #00d2ff, #3a7bd5); padding:15px 30px; text-decoration:none; color:white; font-weight:bold; border-radius:5px; font-size:18px; box-shadow: 0 0 15px rgba(0,210,255,0.5); display: inline-block; position: relative; z-index: 1; transition: 0.3s; margin-bottom: 20px; }}
        .download-btn:hover {{ transform: scale(1.05); box-shadow: 0 0 25px rgba(0,210,255,0.8); }}
        .back-link {{ color:#ffde00; text-decoration:none; font-size:16px; font-weight:bold; position: relative; z-index: 1; display: inline-block; padding-bottom: 30px;}}
        .back-link:hover {{ text-shadow: 0 0 10px #ffde00; }}
    </style>
</head>
<body>
    <video autoplay muted loop playsinline id="bg-video">
        <source src="bg_network.mp4" type="video/mp4">
    </video>
    <h1>✅ {message}</h1>
    <div class="content-box">
        <h3 style="color: #ffde00; margin-top: 0;">🎬 Video Preview ({format_info})</h3>
        <video width="100%" controls autoplay style="border-radius: 8px; outline: none; background: #000; box-shadow: 0 4px 15px rgba(0,0,0,0.5);">
            <source src="{preview_link}" type="video/mp4">
        </video>
        <p style="color:#94a3b8; font-size:12px; margin-bottom:0;">⏳ Note: Generated files are automatically deleted from the server after 15 minutes. Please download now.</p>
    </div>
    <br><a href='{download_link}' class='download-btn'>⬇️ Download MP4 Video</a>
    <br><a href='{back_link}' class='back-link'>⬅ Go Back</a>
</body>
</html>
"""

ERROR_HTML = """
<body style="background: #121212; color: white; font-family: Arial; text-align: center; padding-top: 100px;">
    <h1 style='color: #ff4d4d;'>❌ {message}</h1>
    <p>{details}</p><br><a href='{back_link}' style='color:#00d2ff; text-decoration:none;'>⬅ Go Back</a>
</body>
"""


def parse_float_safe(val):
    try:
        s = str(val or '').strip()
        return float(s) if s != '' else None
    except Exception:
        return None


def get_output_dimensions(aspect_ratio, resolution):
    is_720 = (resolution == '720p')
    if aspect_ratio == '9:16':
        return (720, 1280) if is_720 else (1080, 1920)
    if aspect_ratio == '1:1':
        return (720, 720) if is_720 else (1080, 1080)
    return (1280, 720) if is_720 else (1920, 1080)


def get_media_duration(media_path, fallback=15.0):
    try:
        cmd = [
            'ffprobe', '-i', media_path,
            '-show_entries', 'format=duration',
            '-v', 'quiet', '-of', 'csv=p=0'
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=True)
        val = float(res.stdout.strip())
        return val if val > 0 else fallback
    except Exception:
        return fallback


def get_audio_duration(audio_path):
    return get_media_duration(audio_path, fallback=15.0)


def extract_youtube_id(url):
    pattern = r'(?:v=|\/shorts\/|youtu\.be\/|\/embed\/)([\w-]{11})'
    match = re.search(pattern, url)
    return match.group(1) if match else None


def format_srt_time(seconds):
    sec = max(0.0, float(seconds))
    hrs = int(sec // 3600)
    mins = int((sec % 3600) // 60)
    secs = int(sec % 60)
    millis = int(round((sec - int(sec)) * 1000))
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def hex_to_ass_color(hex_color):
    clean = (hex_color or "#ffffff").lstrip("#")
    if len(clean) != 6:
        return "&H00FFFFFF&"
    r, g, b = clean[0:2], clean[2:4], clean[4:6]
    return f"&H00{b}{g}{r}&".upper()


def summarize_without_api(text, max_sentences=4):
    cleaned = re.sub(r'\s+', ' ', (text or '')).strip()
    if not cleaned:
        return ""
    parts = re.split(r'(?<=[.!?।])\s+', cleaned)
    sentences = [p.strip() for p in parts if len(p.strip()) > 3]
    if not sentences:
        return cleaned[:400]
    if len(sentences) <= max_sentences:
        return " ".join(sentences)
    picked = [sentences[0]]
    step = max(1, len(sentences) // max_sentences)
    for i in range(step, len(sentences), step):
        if len(picked) < max_sentences and sentences[i] not in picked:
            picked.append(sentences[i])
    return " ".join(picked)


def build_scenes_without_api(prompt_text):
    cleaned = re.sub(r'\s+', ' ', (prompt_text or '')).strip()
    raw_chunks = [c.strip() for c in re.split(r'(?<=[.!?।])\s+|\n+', cleaned) if len(c.strip()) > 3]
    if not raw_chunks:
        raw_chunks = [cleaned]

    scenes = []
    for idx, chunk in enumerate(raw_chunks[:5], start=1):
        short_line = chunk[:220]
        scenes.append({
            "scene_no": idx,
            "visual": f"Storybook illustration scene {idx}: {short_line[:90]}, soft lighting, clean composition",
            "voiceover": short_line,
            "duration": 6.0
        })
    return scenes


def map_xfade_transition(trans_name):
    supported = {
        'fade', 'dissolve', 'wipeleft', 'wiperight',
        'wipeup', 'wipedown', 'slideleft', 'slideright',
        'slideup', 'slidedown', 'smoothleft', 'smoothright'
    }
    if trans_name == 'zoom_through':
        return 'fade'
    if trans_name == 'slide_up':
        return 'slideup'
    if trans_name == 'blur':
        return 'dissolve'
    if trans_name == 'flash':
        return 'fade'
    return trans_name if trans_name in supported else 'fade'


def build_srt_file(mode, lang, audio_path, offset_sec, custom_text, srt_path):
    entries = []
    shift = float(offset_sec or 0.0)

    if mode == "manual":
        for line in (custom_text or "").splitlines():
            parts = [p.strip() for p in line.split("|", 2)]
            if len(parts) == 3 and parts[2]:
                start_t = max(0.0, float(parts[0]) + shift)
                end_t = max(start_t + 0.5, float(parts[1]) + shift)
                entries.append((start_t, end_t, parts[2]))
    elif mode == "auto":
        from faster_whisper import WhisperModel
        model = WhisperModel("base", device="cpu", compute_type="int8")
        segments, _ = model.transcribe(audio_path, language=lang)
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                start_t = max(0.0, float(seg.start) + shift)
                end_t = max(start_t + 0.5, float(seg.end) + shift)
                entries.append((start_t, end_t, text))

    if not entries:
        return False

    with open(srt_path, "w", encoding="utf-8") as f:
        for idx, (st, et, txt) in enumerate(entries, start=1):
            f.write(f"{idx}\n{format_srt_time(st)} --> {format_srt_time(et)}\n{txt}\n\n")
    return True


def build_mixed_audio(
    voice_path, bgm_paths, sfx_paths,
    voice_vol, bgm_vol, bgm_dur, bgm_start,
    fade_in, fade_out, sfx_start, sfx_vol,
    total_dur, out_audio
):
    cmd = ['ffmpeg', '-y', '-i', voice_path]
    filters = []
    mix_inputs = []

    v_chain = f"[0:a]volume={voice_vol},aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    if fade_in > 0:
        v_chain += f",afade=t=in:st=0:d={fade_in}"
    if fade_out > 0:
        fo_start = max(0.0, total_dur - fade_out)
        v_chain += f",afade=t=out:st={fo_start}:d={fade_out}"
    v_chain += "[a_voice]"
    filters.append(v_chain)
    mix_inputs.append("[a_voice]")

    next_idx = 1
    valid_bgms = [bp for bp in (bgm_paths or []) if bp and os.path.exists(bp)]
    if valid_bgms:
        bgm_indices = []
        for bp in valid_bgms:
            if bgm_dur <= 0:
                cmd.extend(['-stream_loop', '-1', '-i', bp])
            else:
                cmd.extend(['-i', bp])
            bgm_indices.append(next_idx)
            next_idx += 1

        if len(bgm_indices) == 1:
            bgm_stream = f"[{bgm_indices[0]}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[b_norm];[b_norm]"
            filters.append(bgm_stream)
        else:
            norm_parts = []
            cat_inputs = []
            for k, b_idx in enumerate(bgm_indices):
                norm_parts.append(f"[{b_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[b{k}]")
                cat_inputs.append(f"[b{k}]")
            filters.append(";".join(norm_parts))
            filters.append(f"{''.join(cat_inputs)}concat=n={len(bgm_indices)}:v=0:a=1[bgm_cat];[bgm_cat]")

        bgm_ops = []
        if bgm_dur > 0:
            bgm_ops.append(f"atrim=0:{bgm_dur},asetpts=PTS-STARTPTS")
        if bgm_start > 0:
            delay_bgm_ms = int(round(bgm_start * 1000))
            bgm_ops.append(f"adelay={delay_bgm_ms}:all=1")
        bgm_ops.append(f"volume={bgm_vol},aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a_bgm]")
        filters[-1] = filters[-1] + ",".join(bgm_ops)
        mix_inputs.append("[a_bgm]")

    valid_sfxs = [sp for sp in (sfx_paths or []) if sp and os.path.exists(sp)]
    if valid_sfxs:
        delay_ms = max(0, int(round(sfx_start * 1000)))
        sfx_labels = []
        for idx_s, sp in enumerate(valid_sfxs):
            cmd.extend(['-i', sp])
            lbl = f"[a_sfx_{idx_s}]"
            filters.append(
                f"[{next_idx}:a]adelay={delay_ms}:all=1,volume={sfx_vol},aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo{lbl}"
            )
            sfx_labels.append(lbl)
            next_idx += 1

        if len(sfx_labels) == 1:
            mix_inputs.append(sfx_labels[0])
        else:
            filters.append(f"{''.join(sfx_labels)}amix=inputs={len(sfx_labels)}:duration=longest:dropout_transition=2[a_sfx_all]")
            mix_inputs.append("[a_sfx_all]")

    if len(mix_inputs) == 1:
        cmd.extend([
            '-filter_complex', filters[0],
            '-map', '[a_voice]',
            '-c:a', 'aac', '-b:a', '192k',
            '-t', str(total_dur), out_audio
        ])
    else:
        mix_str = f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:dropout_transition=2[a_out]"
        filters.append(mix_str)
        cmd.extend([
            '-filter_complex', ';'.join(filters),
            '-map', '[a_out]',
            '-c:a', 'aac', '-b:a', '192k',
            '-t', str(total_dur), out_audio
        ])

    subprocess.run(cmd, check=True)


def render_visual_clip(item_path, item_type, item_duration, effect, idx, out_w, out_h, out_clip, fps=25, speed=1.0):
    """Render a single image or video clip safely within Render.com 512MB RAM limits."""
    sp = max(0.25, float(speed or 1.0))
    frames = max(1, int(round(item_duration * fps)))
    norm_scale = f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2"
    fade_out_start = max(0.0, item_duration - 0.8)

    if item_type == 'image':
        z_step = f"{min(0.35, (0.15 * sp) / max(1, frames)):.6f}"
        zoom_in_vf = f"zoompan=z='min(zoom+{z_step},1.22)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={out_w}x{out_h}:fps={fps}"
        zoom_out_vf = f"zoompan=z='max(1.22-{z_step}*on,1.0)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={out_w}x{out_h}:fps={fps}"
        pan_right_vf = f"zoompan=z=1.16:d={frames}:x='(iw-iw/zoom)*min(1,(on/{max(1, frames)})*{sp})':y='ih/2-(ih/zoom/2)':s={out_w}x{out_h}:fps={fps}"
        pan_left_vf = f"zoompan=z=1.16:d={frames}:x='(iw-iw/zoom)*(1-min(1,(on/{max(1, frames)})*{sp}))':y='ih/2-(ih/zoom/2)':s={out_w}x{out_h}:fps={fps}"

        if effect == 'zoom_in':
            vf = f"{norm_scale},{zoom_in_vf},setsar=1"
        elif effect == 'zoom_out':
            vf = f"{norm_scale},{zoom_out_vf},setsar=1"
        elif effect in ('pan_left', 'slide_left'):
            vf = f"{norm_scale},{pan_left_vf},setsar=1"
        elif effect in ('pan_right', 'slide_right'):
            vf = f"{norm_scale},{pan_right_vf},setsar=1"
        elif effect == 'fade_in':
            vf = f"{norm_scale},fade=t=in:st=0:d=0.8,setsar=1"
        elif effect == 'fade_out':
            vf = f"{norm_scale},fade=t=out:st={fade_out_start}:d=0.8,setsar=1"
        elif effect == 'fade_in_out':
            vf = f"{norm_scale},fade=t=in:st=0:d=0.8,fade=t=out:st={fade_out_start}:d=0.8,setsar=1"
        elif effect == 'bw':
            vf = f"{norm_scale},hue=s=0,setsar=1"
        elif effect == 'none':
            vf = f"{norm_scale},setsar=1"
        else:
            kb_effects = [zoom_in_vf, pan_right_vf, zoom_out_vf, pan_left_vf]
            vf = f"{norm_scale},{kb_effects[idx % 4]},setsar=1"

        cmd = [
            'ffmpeg', '-y', '-threads', '2', '-loop', '1', '-i', item_path,
            '-t', str(item_duration), '-vf', vf,
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24',
            '-pix_fmt', 'yuv420p', '-r', str(fps), out_clip
        ]
    else:
        pts_factor = 1.0 / sp
        speed_prefix = f"setpts={pts_factor:.4f}*PTS," if abs(sp - 1.0) > 0.01 else ""
        if effect == 'bw':
            vf = f"{speed_prefix}{norm_scale},hue=s=0,setsar=1"
        elif effect == 'fade_in':
            vf = f"{speed_prefix}{norm_scale},fade=t=in:st=0:d=0.8,setsar=1"
        elif effect == 'fade_out':
            vf = f"{speed_prefix}{norm_scale},fade=t=out:st={fade_out_start}:d=0.8,setsar=1"
        elif effect == 'fade_in_out':
            vf = f"{speed_prefix}{norm_scale},fade=t=in:st=0:d=0.8,fade=t=out:st={fade_out_start}:d=0.8,setsar=1"
        else:
            vf = f"{speed_prefix}{norm_scale},setsar=1"

        cmd = [
            'ffmpeg', '-y', '-threads', '2', '-stream_loop', '-1', '-i', item_path,
            '-t', str(item_duration), '-vf', vf,
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24',
            '-pix_fmt', 'yuv420p', '-r', str(fps), '-an', out_clip
        ]

    subprocess.run(cmd, check=True)


# ------------------- PAGE ROUTES -------------------

@app.route('/')
def home():
    return send_file(os.path.join(FRONTEND_DIR, 'index.html'))


@app.route('/auto_editor')
def auto_editor():
    return send_file(os.path.join(FRONTEND_DIR, 'auto_editor.html'))


@app.route('/image_to_video')
def image_to_video():
    return send_file(os.path.join(FRONTEND_DIR, 'image_to_video.html'))


@app.route('/story_generator')
def story_generator():
    return send_file(os.path.join(FRONTEND_DIR, 'story_generator.html'))


@app.route('/trimmer')
def trimmer_page():
    return send_file(os.path.join(FRONTEND_DIR, 'trimmer.html'))


@app.route('/voice_generator')
def voice_generator_page():
    return send_file(os.path.join(FRONTEND_DIR, 'voice_generator.html'))


# ------------------- IMAGE & VIDEO ANIMATOR ROUTE -------------------

@app.route('/process_image_to_video', methods=['POST'])
@app.route('/process_single_image', methods=['POST'])
def process_image_to_video():
    media_files = request.files.getlist('media_files')
    single_img = request.files.get('image')
    if not media_files and single_img and single_img.filename:
        media_files = [single_img]

    if not media_files:
        return ERROR_HTML.format(message="No media uploaded!", details="Please upload at least one image or video.", back_link="/image_to_video")

    aspect_ratio = request.form.get('aspect_ratio', '16:9')
    resolution = request.form.get('resolution', '720p')
    out_w, out_h = get_output_dimensions(aspect_ratio, resolution)
    fps = 25

    clip_paths = []
    current_timeline_sec = 0.0
    total_dur = 0.0

    try:
        for idx, mf in enumerate(media_files):
            if not mf or not mf.filename:
                continue
            safe_mf = os.path.basename(mf.filename)
            path = os.path.join(TEMP_FOLDER, f"i2v_{int(time.time())}_{idx}_{safe_mf}")
            mf.save(path)

            type_str = 'video' if (mf.mimetype or '').startswith('video') else 'image'
            start_t = parse_float_safe(request.form.get(f'start_{idx}'))
            end_t = parse_float_safe(request.form.get(f'end_{idx}'))
            fallback_dur = parse_float_safe(request.form.get('duration')) or 5.0

            if start_t is None and end_t is not None:
                start_t = 0.0

            if start_t is not None and end_t is not None and end_t > start_t:
                item_duration = end_t - start_t
            else:
                item_duration = fallback_dur

            if start_t is not None and start_t > current_timeline_sec + 0.05:
                gap_dur = start_t - current_timeline_sec
                gap_clip = os.path.join(TEMP_FOLDER, f"i2v_gap_{idx}.mp4")
                subprocess.run([
                    'ffmpeg', '-y', '-threads', '2', '-f', 'lavfi', '-i', f"color=c=black:s={out_w}x{out_h}:r={fps}",
                    '-t', str(gap_dur), '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', gap_clip
                ], check=True)
                clip_paths.append(gap_clip)
                current_timeline_sec += gap_dur
                total_dur += gap_dur

            effect = request.form.get(f'effect_{idx}') or request.form.get('effect') or 'zoom_in'
            speed_val = parse_float_safe(request.form.get(f'speed_{idx}')) or 1.0
            out_clip = os.path.join(TEMP_FOLDER, f"i2v_clip_{idx}.mp4")
            render_visual_clip(path, type_str, item_duration, effect, idx, out_w, out_h, out_clip, fps=fps, speed=speed_val)

            clip_paths.append(out_clip)
            actual_d = get_media_duration(out_clip, fallback=item_duration)
            current_timeline_sec += actual_d
            total_dur += actual_d

        output_path = os.path.join(UPLOAD_FOLDER, 'i2v_output.mp4')
        if len(clip_paths) == 1:
            shutil.copy(clip_paths[0], output_path)
        else:
            concat_file = os.path.join(TEMP_FOLDER, 'i2v_concat.txt')
            with open(concat_file, 'w', encoding='utf-8') as f:
                for cp in clip_paths:
                    clean_cp = cp.replace('\\', '/')
                    f.write(f"file '{clean_cp}'\n")
            subprocess.run([
                'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', concat_file,
                '-c:v', 'copy', '-movflags', '+faststart', output_path
            ], check=True)

        mins = int(total_dur // 60)
        secs = int(round(total_dur % 60))
        dur_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"

        return SUCCESS_HTML.format(
            message="Animated Video Generated Successfully!",
            format_info=f"MP4 • {aspect_ratio} • {resolution} • {dur_str}",
            preview_link="/preview_i2v",
            download_link="/download_i2v",
            back_link="/image_to_video"
        )
    except Exception as e:
        return ERROR_HTML.format(message="Error generating animated video.", details=str(e), back_link="/image_to_video")


@app.route('/preview_i2v')
def preview_i2v():
    path = os.path.join(UPLOAD_FOLDER, 'i2v_output.mp4')
    if not os.path.exists(path):
        return "Video expired and deleted after 15 minutes.", 404
    return send_file(path)


@app.route('/download_i2v')
def download_i2v():
    path = os.path.join(UPLOAD_FOLDER, 'i2v_output.mp4')
    if not os.path.exists(path):
        return ERROR_HTML.format(
            message="File Expired",
            details="This video was automatically deleted after 15 minutes.",
            back_link="/image_to_video"
        ), 404
    return send_file(path, as_attachment=True)


# ------------------- TOOL ROUTES -------------------

@app.route('/do_trim', methods=['POST'])
def do_trim():
    file = request.files.get('media_file')
    start = float(request.form.get('start', 0))
    end = float(request.form.get('end', 0))

    if not file or file.filename == '':
        return "No file selected!", 400

    safe_name = os.path.basename(file.filename)
    input_path = os.path.join(TEMP_FOLDER, f"in_{int(time.time())}_{safe_name}")
    file.save(input_path)

    duration = max(0.1, end - start)
    out_name = f"trimmed_{int(time.time())}_{safe_name}"
    out_path = os.path.join(TRIMMED_DIR, out_name)

    try:
        cmd = ['ffmpeg', '-y', '-ss', str(start), '-i', input_path, '-t', str(duration), out_path]
        subprocess.run(cmd, check=True)
        return send_file(out_path, as_attachment=True)
    except Exception as e:
        return f"Error cutting media: {str(e)}", 500


@app.route('/transcribe_link', methods=['POST'])
def transcribe_link():
    data = request.json or {}
    url = data.get('url', '')
    try:
        if 'youtube.com' in url or 'youtu.be' in url:
            video_id = extract_youtube_id(url)
            if not video_id:
                return jsonify({'status': 'error', 'message': 'Invalid YouTube URL'})

            transcript_list = YouTubeTranscriptApi.get_transcript(video_id, languages=['en', 'hi', 'bn'])
            full_text = " ".join([item['text'] for item in transcript_list])
            summary = summarize_without_api(full_text, max_sentences=4)

            return jsonify({
                'status': 'success',
                'type': 'YouTube',
                'content': full_text,
                'summary': summary or f"YouTube Video Transcript Extracted! Total words: {len(full_text.split())}."
            })
        return jsonify({'status': 'error', 'message': 'Please provide a valid YouTube link.'})
    except Exception:
        return jsonify({
            'status': 'error',
            'message': 'Could not fetch transcript for this video. (Subtitles might be disabled).'
        })


@app.route('/transcribe_media', methods=['POST'])
def transcribe_media():
    url = (request.form.get('url') or '').strip()
    lang = (request.form.get('language') or 'en').strip()
    image_files = request.files.getlist('images')
    video_files = request.files.getlist('videos')

    report_parts = []
    combined_parts = []
    any_success = False

    if url:
        try:
            if 'youtube.com' in url or 'youtu.be' in url:
                video_id = extract_youtube_id(url)
                if not video_id:
                    report_parts.append(f"[Link] Invalid YouTube URL: {url}")
                else:
                    transcript_list = YouTubeTranscriptApi.get_transcript(video_id, languages=[lang, 'en', 'hi', 'bn'])
                    yt_text = " ".join([item['text'] for item in transcript_list]).strip()
                    if yt_text:
                        summary = summarize_without_api(yt_text, max_sentences=4)
                        report_parts.append(f"[YouTube Summary]\n{summary}")
                        combined_parts.append(summary)
                        any_success = True
                    else:
                        report_parts.append("[YouTube Link] Transcript was empty.")
            else:
                report_parts.append(f"[Link] Currently direct link transcript supports YouTube URLs: {url}")
        except Exception as e:
            report_parts.append(f"[YouTube Link Error] {str(e)}")

    for vf in video_files:
        if vf and vf.filename:
            safe_vid = os.path.basename(vf.filename)
            vid_path = os.path.join(TEMP_FOLDER, f"tr_vid_{int(time.time())}_{safe_vid}")
            wav_path = os.path.join(TEMP_FOLDER, f"tr_aud_{int(time.time())}_{os.path.splitext(safe_vid)[0]}.wav")
            try:
                vf.save(vid_path)
                subprocess.run(
                    ['ffmpeg', '-y', '-i', vid_path, '-ac', '1', '-ar', '16000', '-vn', wav_path],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                note = f"Video processed & cleaned up (No API): {safe_vid}"
                report_parts.append(f"[Video Summary]\n{note}")
                combined_parts.append(note)
                any_success = True
            except Exception as e:
                report_parts.append(f"[Video Error: {safe_vid}] {str(e)}")
            finally:
                for p in (vid_path, wav_path):
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass

    for img_f in image_files:
        if img_f and img_f.filename:
            safe_img = os.path.basename(img_f.filename)
            img_path = os.path.join(TEMP_FOLDER, f"tr_img_{int(time.time())}_{safe_img}")
            try:
                img_f.save(img_path)
                extracted_img_text = ""
                try:
                    from PIL import Image
                    import pytesseract
                    with Image.open(img_path) as im:
                        extracted_img_text = (pytesseract.image_to_string(im) or "").strip()
                except Exception:
                    extracted_img_text = ""

                if extracted_img_text:
                    img_summary = summarize_without_api(extracted_img_text, max_sentences=3)
                    report_parts.append(f"[Image Summary: {safe_img}]\n{img_summary}")
                    combined_parts.append(img_summary)
                    any_success = True
                else:
                    note = f"Attached image: {safe_img}"
                    report_parts.append(f"[Image Notes]\n{note}")
                    combined_parts.append(note)
                    any_success = True
            except Exception as e:
                report_parts.append(f"[Image Error: {safe_img}] {str(e)}")
            finally:
                if os.path.exists(img_path):
                    try:
                        os.remove(img_path)
                    except Exception:
                        pass

    if not report_parts:
        return jsonify({'status': 'error', 'message': 'Nothing to transcribe.'}), 400

    return jsonify({
        'status': 'success' if any_success else 'partial',
        'report_text': "\n\n".join(report_parts),
        'combined_text': "\n\n".join(combined_parts)
    })


@app.route('/generate_story', methods=['POST'])
def generate_story():
    data = request.json or {}
    prompt = (data.get('prompt') or '').strip()
    if not prompt:
        return jsonify({'status': 'error', 'message': 'Prompt is empty!'}), 400

    scenes = build_scenes_without_api(prompt)
    return jsonify({
        "status": "success",
        "story_title": f"Scene Breakdown (No API): {prompt[:35]}",
        "scenes": scenes
    })


@app.route('/upload', methods=['POST'])
def upload_files():
    audios = request.files.getlist('audio')
    media_files = request.files.getlist('media_files')
    bgm_files = request.files.getlist('bgm_files')
    sfx_files = request.files.getlist('sfx_files')
    single_sfx = request.files.get('sfx_file')
    if not sfx_files and single_sfx and single_sfx.filename:
        sfx_files = [single_sfx]

    if not audios or audios[0].filename == '':
        return ERROR_HTML.format(message="Audio file missing!", details="", back_link="/auto_editor")

    audio_paths = []
    for i, a in enumerate(audios):
        if a.filename:
            ap = os.path.join(UPLOAD_FOLDER, f'audio_{i}_{os.path.basename(a.filename)}')
            a.save(ap)
            audio_paths.append(ap)

    final_audio_path = os.path.join(UPLOAD_FOLDER, 'final_audio.aac')

    if len(audio_paths) > 1:
        concat_txt = os.path.join(UPLOAD_FOLDER, 'audio_concat.txt')
        with open(concat_txt, 'w', encoding='utf-8') as f:
            for ap in audio_paths:
                clean_ap = ap.replace('\\', '/')
                f.write(f"file '{clean_ap}'\n")
        subprocess.run(
            ['ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', concat_txt, '-c:a', 'aac', final_audio_path],
            check=True
        )
    else:
        final_audio_path = audio_paths[0]

    bgm_paths = []
    for i, bf in enumerate(bgm_files):
        if bf and bf.filename:
            bp = os.path.join(TEMP_FOLDER, f"bgm_{i}_{os.path.basename(bf.filename)}")
            bf.save(bp)
            bgm_paths.append(bp)

    sfx_paths = []
    for i, sf in enumerate(sfx_files):
        if sf and sf.filename:
            sp = os.path.join(TEMP_FOLDER, f"sfx_{i}_{os.path.basename(sf.filename)}")
            sf.save(sp)
            sfx_paths.append(sp)

    media_items = []
    for idx, mf in enumerate(media_files):
        if mf.filename:
            safe_mf = os.path.basename(mf.filename)
            path = os.path.join(UPLOAD_FOLDER, f"{idx}_{safe_mf}")
            mf.save(path)
            type_str = 'video' if (mf.mimetype or '').startswith('video') else 'image'

            start_t = parse_float_safe(request.form.get(f'start_{idx}'))
            end_t = parse_float_safe(request.form.get(f'end_{idx}'))
            d_val = parse_float_safe(request.form.get(f'duration_{idx}'))

            if start_t is None and end_t is not None:
                start_t = 0.0

            custom_dur = None
            if start_t is not None and end_t is not None and end_t > start_t:
                custom_dur = end_t - start_t
            elif d_val is not None and d_val > 0:
                custom_dur = d_val

            media_items.append({
                'path': path,
                'type': type_str,
                'name': safe_mf,
                'start': start_t,
                'end': end_t,
                'custom_dur': custom_dur,
                'effect': request.form.get(f'effect_{idx}', 'auto'),
                'transition': request.form.get(f'trans_{idx}', ''),
                'speed': parse_float_safe(request.form.get(f'speed_{idx}')) or 1.0
            })

    if not media_items:
        return ERROR_HTML.format(message="No media uploaded!", details="", back_link="/auto_editor")

    aspect_ratio = request.form.get('aspect_ratio', '16:9')
    resolution = request.form.get('resolution', '720p')
    out_w, out_h = get_output_dimensions(aspect_ratio, resolution)
    fps = 25

    raw_audio_duration = get_audio_duration(final_audio_path)
    max_video_dur = float(request.form.get('max_video_duration', 0) or 0)
    target_duration = min(raw_audio_duration, max_video_dur) if max_video_dur > 0 else raw_audio_duration

    total_custom_time = sum(item['custom_dur'] for item in media_items if item['custom_dur'])
    auto_count = sum(1 for item in media_items if not item['custom_dur'])
    remaining_time = max(0.0, target_duration - total_custom_time)
    auto_duration = remaining_time / auto_count if auto_count > 0 else 0.0

    clip_paths = []
    clip_durations = []
    clip_transitions = []
    current_timeline_sec = 0.0

    try:
        for idx, item in enumerate(media_items):
            if item['start'] is not None and item['start'] > current_timeline_sec + 0.05:
                gap_dur = item['start'] - current_timeline_sec
                gap_clip = os.path.join(TEMP_FOLDER, f"gap_{idx}.mp4")
                subprocess.run([
                    'ffmpeg', '-y', '-threads', '2', '-f', 'lavfi', '-i', f"color=c=black:s={out_w}x{out_h}:r={fps}",
                    '-t', str(gap_dur), '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', gap_clip
                ], check=True)
                clip_paths.append(gap_clip)
                clip_durations.append(gap_dur)
                clip_transitions.append('none')
                current_timeline_sec += gap_dur

            out_clip = os.path.join(TEMP_FOLDER, f"clip_{idx}.mp4")
            item_duration = item['custom_dur'] if item['custom_dur'] else auto_duration
            if item_duration <= 0:
                item_duration = 1.0

            render_visual_clip(
                item['path'], item['type'], item_duration, item['effect'],
                idx, out_w, out_h, out_clip, fps=fps, speed=item['speed']
            )

            clip_paths.append(out_clip)
            actual_d = get_media_duration(out_clip, fallback=item_duration)
            clip_durations.append(actual_d)
            clip_transitions.append(item.get('transition') or '')
            current_timeline_sec += actual_d

        merged_video_path = os.path.join(TEMP_FOLDER, 'merged_video.mp4')
        fallback_trans = request.form.get('transition_type', 'none')
        trans_dur = float(request.form.get('transition_duration', 0.6) or 0.6)

        active_transitions = [
            (clip_transitions[i] if clip_transitions[i] else fallback_trans)
            for i in range(len(clip_paths) - 1)
        ]
        use_xfade = len(clip_paths) > 1 and any(t and t != 'none' for t in active_transitions)

        if use_xfade:
            min_d = min(clip_durations)
            safe_t = min(trans_dur, max(0.1, min_d - 0.2))
            xf_cmd = ['ffmpeg', '-y', '-threads', '2']
            for cp in clip_paths:
                xf_cmd.extend(['-i', cp])

            xf_filters = []
            cur_dur = clip_durations[0]
            prev_label = "[0:v]"
            for i in range(1, len(clip_paths)):
                raw_t = active_transitions[i - 1]
                xf_t = map_xfade_transition(raw_t if raw_t != 'none' else 'fade')
                offset = max(0.0, cur_dur - safe_t)
                out_label = "[vout]" if i == len(clip_paths) - 1 else f"[v{i}]"
                xf_filters.append(
                    f"{prev_label}[{i}:v]xfade=transition={xf_t}:duration={safe_t}:offset={offset:.3f},format=yuv420p{out_label}"
                )
                cur_dur = cur_dur + clip_durations[i] - safe_t
                prev_label = out_label

            xf_cmd.extend([
                '-filter_complex', ';'.join(xf_filters),
                '-map', '[vout]',
                '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24',
                '-pix_fmt', 'yuv420p', '-r', str(fps),
                merged_video_path
            ])
            subprocess.run(xf_cmd, check=True)
        else:
            concat_file = os.path.join(UPLOAD_FOLDER, 'concat.txt')
            with open(concat_file, 'w', encoding='utf-8') as f:
                for cp in clip_paths:
                    clean_cp = cp.replace('\\', '/')
                    f.write(f"file '{clean_cp}'\n")
            subprocess.run([
                'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', concat_file,
                '-c:v', 'copy', merged_video_path
            ], check=True)

        mixed_audio_path = os.path.join(TEMP_FOLDER, 'mixed_audio.aac')
        voice_vol = float(request.form.get('voice_vol', 1.0) or 1.0)
        bgm_vol = float(request.form.get('bgm_vol', 0.25) or 0.25)
        bgm_dur = float(request.form.get('bgm_duration', 0) or 0)
        bgm_start = float(request.form.get('bgm_start', 0) or 0)
        audio_fade_in = float(request.form.get('audio_fade_in', 0) or 0)
        audio_fade_out = float(request.form.get('audio_fade_out', 0) or 0)
        sfx_start = float(request.form.get('sfx_start', 0) or 0)
        sfx_vol = float(request.form.get('sfx_vol', 0.8) or 0.8)

        build_mixed_audio(
            final_audio_path, bgm_paths, sfx_paths,
            voice_vol, bgm_vol, bgm_dur, bgm_start,
            audio_fade_in, audio_fade_out, sfx_start, sfx_vol,
            target_duration, mixed_audio_path
        )

        output_path = os.path.join(UPLOAD_FOLDER, 'final_video.mp4')
        combine_cmd = [
            'ffmpeg', '-y', '-i', merged_video_path,
            '-i', mixed_audio_path, '-c:v', 'copy', '-c:a', 'aac',
            '-b:a', '192k', '-movflags', '+faststart', '-t', str(target_duration), output_path
        ]
        subprocess.run(combine_cmd, check=True)

        sub_mode = request.form.get('subtitle_mode', 'off')
        if sub_mode in ('auto', 'manual'):
            sub_lang = request.form.get('subtitle_lang', 'bn')
            sub_font = request.form.get('subtitle_font', 'Arial')
            sub_size = request.form.get('subtitle_size', '28')
            sub_color = hex_to_ass_color(request.form.get('subtitle_color', '#ffffff'))
            sub_offset = request.form.get('subtitle_offset', '0')
            custom_subs = request.form.get('custom_subtitles', '')

            srt_file = os.path.join(TEMP_FOLDER, 'subtitles.srt')
            has_subs = build_srt_file(sub_mode, sub_lang, final_audio_path, sub_offset, custom_subs, srt_file)

            if has_subs:
                subbed_out = os.path.join(UPLOAD_FOLDER, 'final_video_subtitled.mp4')
                escaped_srt = srt_file.replace('\\', '/').replace(':', '\\:')
                style_str = f"FontName={sub_font},FontSize={sub_size},PrimaryColour={sub_color}"
                burn_cmd = [
                    'ffmpeg', '-y', '-threads', '2', '-i', output_path,
                    '-vf', f"subtitles='{escaped_srt}':force_style='{style_str}'",
                    '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '24',
                    '-c:a', 'copy', '-movflags', '+faststart', subbed_out
                ]
                subprocess.run(burn_cmd, check=True)
                shutil.move(subbed_out, output_path)

        mins = int(target_duration // 60)
        secs = int(round(target_duration % 60))
        dur_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"

        return SUCCESS_HTML.format(
            message="Final MP4 Video Generated Successfully!",
            format_info=f"MP4 • {aspect_ratio} • {resolution} • {dur_str}",
            preview_link="/preview_auto",
            download_link="/download",
            back_link="/auto_editor"
        )
    except Exception as e:
        return ERROR_HTML.format(message="Error generating video.", details=str(e), back_link="/auto_editor")


@app.route('/download')
def download():
    path = os.path.join(UPLOAD_FOLDER, 'final_video.mp4')
    if not os.path.exists(path):
        return ERROR_HTML.format(
            message="File Expired",
            details="This video was automatically deleted after 15 minutes.",
            back_link="/auto_editor"
        ), 404
    return send_file(path, as_attachment=True)


@app.route('/preview_auto')
def preview_auto():
    path = os.path.join(UPLOAD_FOLDER, 'final_video.mp4')
    if not os.path.exists(path):
        return "Video expired and deleted after 15 minutes.", 404
    return send_file(path)


@app.route('/generate_voice', methods=['POST'])
def generate_voice():
    data = request.json or {}
    text = (data.get('text') or '').strip()
    voice = data.get('voice', 'en-US-AndrewNeural')
    rate = data.get('rate', '+0%')
    pitch = data.get('pitch', '+0Hz')

    if not text:
        return jsonify({'status': 'error', 'message': 'Script is empty!'}), 400

    out_name = f"voice_{int(time.time() * 1000)}.mp3"
    out_path = os.path.join(UPLOAD_FOLDER, out_name)

    try:
        async def _run():
            communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
            await communicate.save(out_path)

        asyncio.run(_run())
        return jsonify({
            'status': 'success',
            'audio_url': f'/get_voice/{out_name}',
            'filename': out_name
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@app.route('/get_voice/<filename>')
def get_voice(filename):
    safe_name = os.path.basename(filename)
    path = os.path.join(UPLOAD_FOLDER, safe_name)
    if not os.path.exists(path):
        return "Audio expired and deleted after 15 minutes.", 404
    return send_file(path)


# ------------------- 15-MINUTE AUTO CLEANUP -------------------

def auto_cleanup_files():
    while True:
        now = time.time()
        cutoff = 15 * 60  # 15 minutes
        for folder in (UPLOAD_FOLDER, TEMP_FOLDER, TRIMMED_DIR, PROJECTS_FOLDER):
            if not os.path.exists(folder):
                continue
            for fname in os.listdir(folder):
                fpath = os.path.join(folder, fname)
                if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > cutoff:
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
        time.sleep(180)


threading.Thread(target=auto_cleanup_files, daemon=True).start()


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 7860))
    print(f"🚀 AI Video Studio is running on Port {port}!")
    app.run(host='0.0.0.0', debug=False, threaded=True, port=port)
