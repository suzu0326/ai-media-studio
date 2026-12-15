import os
import uuid
import time
import requests
from functools import wraps
from flask import Flask, request, render_template_string, jsonify, Response, send_from_directory, session

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-to-a-random-secret-string")

# ============================================================
# 1. BACK OFFICE LOGIN (change these!)
# ============================================================
BACKOFFICE_USER = "juliet"
BACKOFFICE_PASS = "undercover"

# ============================================================
# 2. REPLICATE API KEY (paste your new valid r8_... token here)
# ============================================================
REPLICATE_API_KEY = os.environ.get("REPLICATE_API_TOKEN")

# Local folder for processed videos
PROCESSED_FOLDER = os.path.join(os.getcwd(), "processed_videos")
os.makedirs(PROCESSED_FOLDER, exist_ok=True)

# ============================================================
# AUTH DECORATOR (Basic Auth for browser privacy)
# ============================================================
def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or auth.username != BACKOFFICE_USER or auth.password != BACKOFFICE_PASS:
            return Response(
                "Back Office Login Required", 401,
                {"WWW-Authenticate": 'Basic realm="InventRender Back Office"'}
            )
        return f(*args, **kwargs)
    return decorated

# ============================================================
# FULL DARK-MODE BACK OFFICE HTML
# ============================================================
HTML = """<!DOCTYPE html>
<html>
<head>
    <title>InventRender Back Office</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="robots" content="noindex, nofollow">
    <style>
        *{margin:0;padding:0;box-sizing:border-box}
        body{font-family:system-ui;background:#0f172a;color:#e2e8f0;min-height:100vh;padding:24px}
        .container{max-width:900px;margin:0 auto}
        .header{text-align:center;margin-bottom:28px}
        .header h1{font-size:2.2em;color:#818cf8}
        .header p{color:#94a3b8;margin-top:6px}
        .card{background:#1e293b;border:1px solid #334155;border-radius:18px;padding:24px;margin-bottom:20px}
        .card h2{color:#a5b4fc;margin-bottom:16px}
        textarea,input[type="text"]{width:100%;padding:12px;border:1px solid #475569;border-radius:10px;background:#0f172a;color:#e2e8f0;font-size:15px;font-family:inherit;margin-bottom:12px}
        textarea{resize:vertical}
        button{width:100%;background:#6366f1;color:#fff;border:none;padding:14px;border-radius:10px;font-size:16px;font-weight:600;cursor:pointer}
        button:hover{background:#4f46e5}
        button:disabled{opacity:0.6;cursor:not-allowed}
        .result{margin-top:20px;text-align:center;min-height:150px}
        .result img,.result video{max-width:100%;border-radius:12px}
        .loading{text-align:center;padding:24px;color:#94a3b8}
        .loader{display:inline-block;width:36px;height:36px;border:4px solid #334155;border-top:4px solid #818cf8;border-radius:50%;animation:spin 1s linear infinite}
        @keyframes spin{0%{transform:rotate(0deg)}100%{transform:rotate(360deg)}}
        .error{background:#450a0a;color:#fca5a5;padding:12px;border-radius:10px}
        .footer{text-align:center;color:#64748b;font-size:12px;margin-top:20px}
    </style>
</head>
<body>
<div class="container">
    <div class="header">
        <h1>🎨 InventRender Back Office</h1>
        <p>Private AI Image &amp; Video Studio</p>
    </div>

    <div class="card">
        <h2>🖼️ Image Generator (Flux Schnell)</h2>
        <textarea id="imagePrompt" rows="3" placeholder="Describe the image you want to create..."></textarea>
        <button id="imageBtn" onclick="generateImage()">✨ Generate Image</button>
        <div id="imageResult" class="result"></div>
    </div>

    <div class="card">
        <h2>🎬 Video Generator (Wan 2.2 Fast)</h2>
        <textarea id="videoPrompt" rows="3" placeholder="Describe the video scene..."></textarea>
        <input type="text" id="overlayText" placeholder="Optional text overlay (e.g. What Was Hidden. Disclosed.)">
        <input type="text" id="audioUrl" placeholder="Optional audio URL (mp3)">
        <button id="videoBtn" onclick="generateVideo()">🎥 Generate Video</button>
        <div id="videoResult" class="result"></div>
    </div>

    <div class="footer">Private Back Office • Powered by Replicate</div>
</div>
<script>
    async function generateImage(){
        const prompt = document.getElementById('imagePrompt').value.trim();
        const resultDiv = document.getElementById('imageResult');
        const btn = document.getElementById('imageBtn');
        if(!prompt){alert('Please enter a prompt');return;}
        btn.disabled = true;
        resultDiv.innerHTML='<div class="loading"><div class="loader"></div><p>Creating your image...</p></div>';
        try{
            const resp = await fetch('/admin/quick_generate_api', {
                method:'POST',
                headers:{'Content-Type':'application/json'},
                body:JSON.stringify({prompt})
            });
            const data = await resp.json();
            if(data.success) resultDiv.innerHTML=`<img src="${data.image_url}" alt="Generated Image">`;
            else resultDiv.innerHTML=`<div class="error">❌ ${data.error}</div>`;
        }catch(e){ resultDiv.innerHTML=`<div class="error">❌ Error: ${e.message}</div>`; }
        btn.disabled = false;
    }

    async function generateVideo(){
        const prompt = document.getElementById('videoPrompt').value.trim();
        const overlay_text = document.getElementById('overlayText').value.trim();
        const audio_url = document.getElementById('audioUrl').value.trim();
        const resultDiv = document.getElementById('videoResult');
        const btn = document.getElementById('videoBtn');
        if(!prompt){alert('Please enter a video prompt');return;}
        btn.disabled = true;
        resultDiv.innerHTML='<div class="loading"><div class="loader"></div><p>Generating video (may take 1–3 minutes)...</p></div>';
        try{
            const resp = await fetch('/admin/generate_replicate_video', {
                method:'POST',
                headers:{'Content-Type':'application/json'},
                body:JSON.stringify({prompt, overlay_text, audio_url})
            });
            const data = await resp.json();
            if(data.success) resultDiv.innerHTML=`<video controls src="${data.video_url}"></video>`;
            else resultDiv.innerHTML=`<div class="error">❌ ${data.error}</div>`;
        }catch(e){ resultDiv.innerHTML=`<div class="error">❌ Error: ${e.message}</div>`; }
        btn.disabled = false;
    }
</script>
</body>
</html>"""

@app.route('/')
@require_auth
def home():
    return render_template_string(HTML)

# ============================================================
# IMAGE GENERATION ROUTE (Flux Schnell)
# ============================================================
@app.route('/admin/quick_generate_api', methods=['POST'])
@require_auth
def quick_generate_api():
    data = request.get_json(silent=True) or {}
    prompt = data.get('prompt', '').strip()
    if not prompt:
        return jsonify({'success': False, 'error': 'No prompt'}), 400

    headers = {
        "Authorization": f"Bearer {REPLICATE_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "input": {
            "prompt": prompt,
            "num_outputs": 1,
            "aspect_ratio": "1:1"
        }
    }
    try:
        resp = requests.post(
            "https://api.replicate.com/v1/models/black-forest-labs/flux-schnell/predictions",
            json=payload, headers=headers, timeout=30
        )
        if resp.status_code not in (200, 201):
            return jsonify({'success': False, 'error': f'Replicate API error: {resp.status_code} - {resp.text}'}), 500

        pred = resp.json()
        get_url = pred['urls']['get']

        for _ in range(30):
            time.sleep(2)
            result = requests.get(get_url, headers=headers, timeout=15).json()
            status = result.get('status')
            if status == 'succeeded':
                output = result.get('output')
                image_url = output[0] if isinstance(output, list) else output
                return jsonify({'success': True, 'image_url': image_url})
            if status in ('failed', 'canceled'):
                return jsonify({'success': False, 'error': f'Generation failed: {result.get("error")}'}), 500

        return jsonify({'success': False, 'error': 'Timeout waiting for image'}), 504
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ============================================================
# VIDEO GENERATION ROUTE (Wan 2.2 T2V Fast + optional overlay)
# ============================================================
@app.route('/admin/generate_replicate_video', methods=['POST'])
@require_auth
def admin_generate_replicate_video():
    data = request.get_json(silent=True) or {}
    prompt = data.get('prompt', '').strip()
    overlay_text = data.get('overlay_text', '').strip()
    audio_url = data.get('audio_url', '').strip()
    if not prompt:
        return jsonify({'success': False, 'error': 'Prompt is required'}), 400

    headers = {
        "Authorization": f"Bearer {REPLICATE_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "input": {
            "prompt": prompt,
            "num_frames": 81,
            "resolution": "720p",
            "go_fast": True,
            "aspect_ratio": "16:9",
            "frames_per_second": 16
        }
    }
    try:
        resp = requests.post(
            "https://api.replicate.com/v1/models/wan-video/wan-2.2-t2v-fast/predictions",
            json=payload, headers=headers, timeout=30
       
