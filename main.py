import os
import time
import json
import sqlite3
import hashlib
import secrets
import random
import requests
from flask import Flask, request, render_template_string, redirect, url_for, session, jsonify
from flask_cors import CORS
import stripe

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # 50 MB max upload
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(16))
CORS(app, supports_credentials=True)

# ========== CONFIG ==========
REPLICATE_API_KEY = os.environ.get("REPLICATE_API_KEY")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "default")
ADMIN_PASSWORD_HASH = hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()

if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

# ========== DB ==========
def get_db():
    conn = sqlite3.connect('orders.db', check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS customers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id TEXT UNIQUE,
        email TEXT UNIQUE,
        password_hash TEXT,
        full_name TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS credits (
        customer_id INTEGER,
        balance INTEGER DEFAULT 0,
        FOREIGN KEY(customer_id) REFERENCES customers(id)
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS user_credits (
        email TEXT PRIMARY KEY,
        credits INTEGER DEFAULT 0
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id INTEGER,
        customer_email TEXT,
        customer_ideas TEXT,
        product_name TEXT,
        status TEXT DEFAULT 'pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS order_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER,
        customer_idea TEXT,
        expanded_prompt TEXT,
        generated_image_url TEXT,
        status TEXT DEFAULT 'pending',
        FOREIGN KEY(order_id) REFERENCES orders(id)
    )''')
    conn.commit()
    conn.close()

init_db()

# ========== HELPERS ==========
def generate_customer_id():
    while True:
        cid = f"INV-{random.randint(1000, 9999)}"
        conn = get_db()
        c = conn.cursor()
        c.execute('SELECT id FROM customers WHERE customer_id = ?', (cid,))
        if not c.fetchone():
            conn.close()
            return cid
        conn.close()

def get_customer_by_email(email):
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT id, customer_id, email, password_hash FROM customers WHERE email = ?', (email,))
    row = c.fetchone()
    conn.close()
    return row

def get_customer_by_id_or_email(identifier):
    conn = get_db()
    c = conn.cursor()
    if identifier.startswith('INV-'):
        c.execute('SELECT id, customer_id, email, password_hash FROM customers WHERE customer_id = ?', (identifier,))
    else:
        c.execute('SELECT id, customer_id, email, password_hash FROM customers WHERE email = ?', (identifier,))
    row = c.fetchone()
    conn.close()
    return row

def get_customer_credit_balance(customer_id):
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT balance FROM credits WHERE customer_id = ?', (customer_id,))
    row = c.fetchone()
    if not row:
        c.execute('INSERT INTO credits (customer_id, balance) VALUES (?, 0)', (customer_id,))
        conn.commit()
        balance = 0
    else:
        balance = row[0]
    conn.close()
    return balance

def add_customer_credits(customer_id, amount):
    conn = get_db()
    c = conn.cursor()
    c.execute('INSERT INTO credits (customer_id, balance) VALUES (?, ?) ON CONFLICT(customer_id) DO UPDATE SET balance = balance + ?', (customer_id, amount, amount))
    conn.commit()
    conn.close()

def deduct_customer_credits(customer_id, amount):
    conn = get_db()
    c = conn.cursor()
    c.execute('UPDATE credits SET balance = balance - ? WHERE customer_id = ? AND balance >= ?', (amount, customer_id, amount))
    updated = c.rowcount
    conn.commit()
    conn.close()
    return updated > 0

def get_guest_credit_balance(email):
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT credits FROM user_credits WHERE email = ?', (email,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else 0

def add_guest_credits(email, amount):
    conn = get_db()
    c = conn.cursor()
    c.execute('INSERT INTO user_credits (email, credits) VALUES (?, ?) ON CONFLICT(email) DO UPDATE SET credits = credits + ?', (email, amount, amount))
    conn.commit()
    conn.close()

def deduct_guest_credits(email, amount):
    conn = get_db()
    c = conn.cursor()
    c.execute('UPDATE user_credits SET credits = credits - ? WHERE email = ? AND credits >= ?', (amount, email, amount))
    updated = c.rowcount
    conn.commit()
    conn.close()
    return updated > 0

def get_credit_balance(email):
    balance = get_guest_credit_balance(email)
    if balance > 0:
        return balance
    customer = get_customer_by_email(email)
    if customer:
        return get_customer_credit_balance(customer[0])
    return 0

def deduct_credits(email, amount):
    if deduct_guest_credits(email, amount):
        return True
    customer = get_customer_by_email(email)
    if customer and deduct_customer_credits(customer[0], amount):
        return True
    return False

def add_credits(email, amount):
    customer = get_customer_by_email(email)
    if customer:
        add_customer_credits(customer[0], amount)
    else:
        add_guest_credits(email, amount)

# ========== CUSTOMER ROUTES ==========
@app.route('/api/signup', methods=['POST'])
def signup():
    data = request.json
    email = data.get('email', '').strip().lower()
    password = data.get('password', '')
    if not email or len(password) < 6:
        return jsonify({'success': False, 'error': 'Valid email and password (min 6 characters) required'}), 400
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT id FROM customers WHERE email = ?', (email,))
    if c.fetchone():
        conn.close()
        return jsonify({'success': False, 'error': 'Email already registered'}), 400
    hashed = hashlib.sha256(password.encode()).hexdigest()
    customer_id_str = generate_customer_id()
    c.execute('INSERT INTO customers (customer_id, email, password_hash) VALUES (?, ?, ?)', (customer_id_str, email, hashed))
    cust_id = c.lastrowid
    guest_credits = get_guest_credit_balance(email)
    if guest_credits > 0:
        add_customer_credits(cust_id, guest_credits)
        deduct_guest_credits(email, guest_credits)
    else:
        c.execute('INSERT INTO credits (customer_id, balance) VALUES (?, 5)', (cust_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'customer_id': customer_id_str, 'email': email, 'credits': get_credit_balance(email)})

@app.route('/api/login', methods=['POST'])
def login():
    data = request.json
    identifier = data.get('identifier', '').strip()
    password = data.get('password', '')
    if not identifier or not password:
        return jsonify({'success': False, 'error': 'Email/Customer ID and password required'}), 400
    row = get_customer_by_id_or_email(identifier)
    if not row:
        return jsonify({'success': False, 'error': 'Invalid credentials'}), 401
    cust_id, cust_id_str, email, hashed = row
    if hashlib.sha256(password.encode()).hexdigest() != hashed:
        return jsonify({'success': False, 'error': 'Invalid credentials'}), 401
    balance = get_customer_credit_balance(cust_id)
    guest_credits = get_guest_credit_balance(email)
    if guest_credits > 0:
        add_customer_credits(cust_id, guest_credits)
        deduct_guest_credits(email, guest_credits)
        balance += guest_credits
    return jsonify({'success': True, 'customer_id': cust_id_str, 'email': email, 'credits': balance})

@app.route('/api/customer/credits', methods=['GET'])
def get_credits():
    identifier = request.args.get('identifier')
    if not identifier:
        return jsonify({'error': 'Customer ID or email required'}), 400
    row = get_customer_by_id_or_email(identifier)
    if row:
        return jsonify({'credits': get_customer_credit_balance(row[0])})
    return jsonify({'credits': get_guest_credit_balance(identifier)})

@app.route('/api/batch-order', methods=['POST'])
def batch_order():
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'Invalid JSON'}), 400
    email = data.get('email')
    ideas = data.get('prompts', [])
    product = data.get('product', '20 AI Product Photos')
    use_credits = data.get('use_credits', False)
    if not email or not ideas:
        return jsonify({'success': False, 'error': 'Email and ideas required'}), 400
    if len(ideas) > 20:
        return jsonify({'success': False, 'error': 'Maximum 20 images'}), 400
    if use_credits:
        balance = get_credit_balance(email)
        if balance < len(ideas):
            return jsonify({'success': False, 'error': f'Insufficient credits. You have {balance} credits, need {len(ideas)}.'}), 402
        deduct_credits(email, len(ideas))
    conn = get_db()
    c = conn.cursor()
    ideas_json = json.dumps(ideas)
    customer = get_customer_by_email(email)
    customer_id = customer[0] if customer else None
    c.execute('INSERT INTO orders (customer_id, customer_email, customer_ideas, product_name, status) VALUES (?, ?, ?, ?, ?)', (customer_id, email, ideas_json, product, 'pending'))
    order_id = c.lastrowid
    for idea in ideas:
        c.execute('INSERT INTO order_items (order_id, customer_idea) VALUES (?, ?)', (order_id, idea))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'order_id': order_id, 'image_count': len(ideas)})

# ========== STRIPE ==========
@app.route('/create-checkout-session', methods=['POST'])
def create_checkout_session():
    if not STRIPE_SECRET_KEY:
        return jsonify({'error': 'Stripe not configured'}), 500
    data = request.json
    email = data.get('email')
    credits = data.get('credits', 20)
    amount = data.get('amount', 9.99)
    if not email:
        return jsonify({'error': 'Email required'}), 400
    try:
        checkout_session = stripe.checkout.Session.create(
            customer_email=email,
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'usd',
                    'product_data': {'name': f'{credits} AI Credits'},
                    'unit_amount': int(amount * 100),
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url=request.host_url + 'success?session_id={CHECKOUT_SESSION_ID}',
            cancel_url=request.host_url + 'cancel',
            metadata={'email': email, 'credits': str(credits)}
        )
        return jsonify({'url': checkout_session.url})
    except Exception as e:
        return jsonify({'error': str(e)}), 400

@app.route('/webhook', methods=['POST'])
def stripe_webhook():
    payload = request.get_data(as_text=True)
    try:
        event = json.loads(payload)
        if event['type'] == 'checkout.session.completed':
            session_data = event['data']['object']
            email = session_data['metadata']['email']
            credits = int(session_data['metadata']['credits'])
            add_credits(email, credits)
        return '', 200
    except:
        return '', 400

@app.route('/success')
def success():
    return '<html><body style="text-align:center;padding:50px"><h2>✅ Payment Successful!</h2><p>Credits added to your account.</p><a href="/admin">Return to InventRender</a></body></html>'

@app.route('/cancel')
def cancel():
    return '<html><body style="text-align:center;padding:50px"><h2>Payment Cancelled</h2><p>No charges were made.</p><a href="/admin">Return to InventRender</a></body></html>'

# ========== ADMIN TEMPLATES ==========
ADMIN_LOGIN_PAGE = """
<!DOCTYPE html>
<html>
<head><title>Admin Login</title>
<style>
body{font-family:system-ui;background:#667eea;padding:20px}
.container{max-width:400px;margin:100px auto;background:white;padding:30px;border-radius:24px}
input{width:100%;padding:10px;margin:10px 0;border-radius:8px;border:1px solid #ccc}
button{background:#667eea;color:white;padding:10px;border:none;border-radius:8px;width:100%}
</style>
</head>
<body>
<div class="container">
    <h2>Admin Login</h2>
    <form method="post">
        <input type="password" name="password" placeholder="Password" required>
        <button type="submit">Login</button>
    </form>
</div>
</body>
</html>
"""

ADMIN_BASE = """
<!DOCTYPE html>
<html>
<head>
    <title>Admin – InventRender</title>
    <style>
        *{margin:0;padding:0;box-sizing:border-box}
        body{font-family:system-ui;background:#f0f2f5;padding:20px}
        .container{max-width:1400px;margin:0 auto}
        h1{color:#667eea;margin-bottom:20px}
        .logout{float:right;color:#667eea;text-decoration:none}
        .tabs{display:flex;gap:10px;margin-bottom:20px;border-bottom:2px solid #ddd;padding-bottom:10px}
        .tab{background:#e9ecef;padding:10px 20px;border-radius:8px 8px 0 0;cursor:pointer;text-decoration:none;color:#333}
        .tab.active{background:#667eea;color:white}
        .tab-content{background:white;border-radius:12px;padding:20px;box-shadow:0 2px 8px rgba(0,0,0,0.1)}
        button{padding:8px 16px;margin:4px;cursor:pointer;border-radius:6px;border:none}
        .btn-primary{background:#667eea;color:white}
        .btn-success{background:#28a745;color:white}
        .btn-warning{background:#ffc107;color:#333}
        .image-thumb{max-width:80px;max-height:80px;cursor:pointer;border-radius:6px}
        table{width:100%;border-collapse:collapse}
        th,td{padding:12px;border:1px solid #ddd;text-align:left}
        th{background:#667eea;color:white}
        .status-pending{color:orange;font-weight:bold}
        .status-generated{color:blue}
        textarea{width:100%;padding:8px;border-radius:6px;border:1px solid #ddd}
        .grid-4 { display:grid; grid-template-columns: 1fr 1fr; gap:12px; margin-top:12px; }
        .grid-4 img, .grid-4 video { width:100%; border-radius:8px; }
    </style>
</head>
<body>
<div class="container">
    <h1>🔧 InventRender Admin</h1>
    <a href="/admin/logout" class="logout">Logout</a>
    <div class="tabs">
        <a href="/admin/dashboard" class="tab">📋 Orders</a>
        <a href="/admin/quick_generate" class="tab">✨ Quick Generate</a>
        <a href="/admin/video_replicate" class="tab">🎬 AI Video Generator</a>
        <a href="/admin/credits" class="tab">💰 Credits</a>
    </div>
    <div class="tab-content">
        {% block content %}{% endblock %}
    </div>
</div>
<script>
    function showImage(url) {}
    function expandPrompt(orderId, itemId, customerIdea) {
        fetch('/admin/expand_prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ order_id: orderId, item_id: itemId, customer_idea: customerIdea })
        }).then(r => r.json()).then(data => {
            if (data.expanded_prompt) {
                document.getElementById(`prompt_${orderId}_${itemId}`).value = data.expanded_prompt;
            } else alert('Error: ' + data.error);
        });
    }
    function updatePrompt(orderId, itemId) {
        var newPrompt = document.getElementById(`prompt_${orderId}_${itemId}`).value;
        fetch('/admin/update_prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ order_id: orderId, item_id: itemId, expanded_prompt: newPrompt })
        }).then(r => r.json()).then(data => {
            if (data.success) alert('Prompt saved!');
            else alert('Error: ' + data.error);
        });
    }
    function generateImage(orderId, itemId) {
        var prompt = document.getElementById(`prompt_${orderId}_${itemId}`).value;
        if (!prompt) { alert('Please enter a prompt first.'); return; }
        fetch('/admin/generate_single', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ order_id: orderId, item_id: itemId, prompt: prompt })
        }).then(r => r.json()).then(data => {
            if (data.success) location.reload();
            else alert('Error: ' + data.error);
        });
    }
</script>
</body>
</html>
"""

DASHBOARD_CONTENT = """
<h2>📋 Orders</h2>
{% for order in orders %}
<div style="background:#f8f9fa; border-radius:12px; margin-bottom:30px; padding:15px;">
    <h3>Order #{{ order[0] }} – {{ order[3] }} ({{ order[4] }})</h3>
    <p><strong>Customer:</strong> {{ order[1] }}</p>
    <p><strong>Created:</strong> {{ order[5] }}</p>
    <table>
        <thead><tr><th>#</th><th>Customer Idea</th><th>Expanded Prompt</th><th>Status</th><th>Image</th><th>Actions</th></tr></thead>
        <tbody>
        {% for item in order[6] %}
        <tr>
            <td>{{ loop.index }}</td>
            <td>{{ item[1] }}</td>
            <td><textarea id="prompt_{{ order[0] }}_{{ item[0] }}" rows="3">{{ item[2] or '' }}</textarea></td>
            <td class="status-{{ item[3] }}">{{ item[3] }}</td>
            <td>{% if item[4] %}<img src="{{ item[4] }}" class="image-thumb">{% else %}No image{% endif %}</td>
            <td>
                <button class="btn-warning" onclick="expandPrompt({{ order[0] }}, {{ item[0] }}, '{{ item[1]|replace("'", "\\'") }}')">Expand</button>
                <button class="btn-primary" onclick="updatePrompt({{ order[0] }}, {{ item[0] }})">Save</button>
                <button class="btn-success" onclick="generateImage({{ order[0] }}, {{ item[0] }})">Generate</button>
                {% if item[4] %}<a href="{{ item[4] }}" download><button>Download</button></a>{% endif %}
            </td>
        </tr>
        {% endfor %}
        </tbody>
    </table>
    <form method="post" action="/admin/mark_delivered">
        <input type="hidden" name="order_id" value="{{ order[0] }}">
        <button class="btn-primary" type="submit">Mark Delivered</button>
    </form>
</div>
{% endfor %}
"""

QUICK_GENERATE_CONTENT = """
<h2>✨ Quick Generate – 4 images at once</h2>
<div>
    <input type="text" id="quickPrompt" placeholder="Enter prompt..." style="width:70%;padding:10px;border-radius:8px;margin-right:10px;">
    <button id="quickGenerateBtn" class="btn-primary" style="padding:10px 20px;">Generate 4 Images</button>
</div>
<div id="quickLoading" style="display:none;margin:20px 0;">Generating 4 images... (10-30 seconds)</div>
<div id="quickResult" style="display:none;margin-top:20px;">
    <div id="quickGrid" class="grid-4"></div>
    <button id="quickClearBtn" class="btn-warning">Clear</button>
</div>
<script>
    document.getElementById('quickGenerateBtn').onclick = async function() {
        var prompt = document.getElementById('quickPrompt').value;
        if (!prompt) { alert('Enter a prompt'); return; }
        this.disabled = true;
        document.getElementById('quickLoading').style.display = 'block';
        document.getElementById('quickResult').style.display = 'none';
        try {
            const r = await fetch('/admin/quick_generate_api', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                credentials: 'include',
                body: JSON.stringify({prompt: prompt})
            });
            const data = await r.json();
            if (data.success && data.image_urls) {
                const grid = document.getElementById('quickGrid');
                grid.innerHTML = '';
                data.image_urls.forEach(url => {
                    const img = document.createElement('img');
                    img.src = url;
                    grid.appendChild(img);
                });
                document.getElementById('quickResult').style.display = 'block';
            } else alert('Error: ' + (data.error || 'Unknown'));
        } catch (err) { alert('Request failed: ' + err.message); }
        finally { this.disabled = false; document.getElementById('quickLoading').style.display = 'none'; }
    };
    document.getElementById('quickClearBtn').onclick = function() {
        document.getElementById('quickPrompt').value = '';
        document.getElementById('quickResult').style.display = 'none';
    };
    body: JSON.stringify({ prompt: prompt, model: model, count: parseInt(document.getElementById('countSelect').value) })
</script>
"""

CREDITS_CONTENT = """
<h2>💰 Customer Credits</h2>
<table>
    <thead><tr><th>Customer ID</th><th>Email</th><th>Credits</th><th>Created</th></tr></thead>
    <tbody>
    {% for cust in customers %}
    <tr><td>{{ cust[0] }}</td><td>{{ cust[1] }}</td><td>{{ cust[2] }}</td><td>{{ cust[3] }}</td></tr>
    {% endfor %}
    </tbody>
</table>
"""

REPLICATE_VIDEO_CONTENT = """
<h2>🎬 AI Video Generation – 4 videos at once</h2>
<style>
.drop-zone {
  border: 2px dashed #667eea; border-radius: 12px; padding: 20px;
  text-align: center; color: #555; background: #f8f9ff;
  cursor: pointer; transition: all 0.2s; margin-bottom: 12px;
}
.drop-zone.dragover { background: #eef2ff; border-color: #4f46e5; transform: scale(1.01); }
.preview-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(100px, 1fr)); gap: 8px; margin: 10px 0; }
.preview-item { position: relative; aspect-ratio: 1/1; border-radius: 8px; overflow: hidden; border: 1px solid #ddd; cursor: grab; }
.preview-item img { width: 100%; height: 100%; object-fit: cover; pointer-events: none; }
.preview-item .remove-btn {
  position: absolute; top: 4px; right: 4px; width: 22px; height: 22px;
  border-radius: 50%; background: rgba(0,0,0,0.7); color: #fff;
  border: none; cursor: pointer; font-size: 14px; line-height: 1;
}
.summary-bar { font-size: 0.85rem; color: #4f46e5; margin: 6px 0; }
</style>

<label>Select AI Model:</label>
<select id="modelSelect" style="width:100%;padding:10px;border-radius:8px;margin-bottom:10px;">
    <option value="wan">Wan 2.2 (Recommended)</option>
    <option value="veo">Google Veo 3 (Strict filtering)</option>
    <option value="kling">Kling 2.1</option>
    <option value="hailuo">Hailuo 02</option>
</select>

<label>Number of videos:</label>
<select id="countSelect" style="width:100%;padding:10px;border-radius:8px;margin-bottom:10px;">
    <option value="1">1 video (cheapest)</option>
    <option value="4">4 videos (compare)</option>
</select>

<div style="margin-bottom:15px;">
    <label>Select AI Model:</label>
    <select id="modelSelect" style="width:100%;padding:10px;border-radius:8px;margin-bottom:15px;">
        <option value="wan">Wan 2.2 (Recommended)</option>
        <option value="veo">Google Veo 3 (Strict filtering)</option>
        <option value="kling">Kling 2.1</option>
        <option value="hailuo">Hailuo 02</option>
    </select>

    <label><strong>Upload Source Images (optional – for Image-to-Video):</strong></label>
    <div id="dropZone" class="drop-zone" tabindex="0">
        <strong>Drag & drop images here</strong> or <span style="color:#667eea;text-decoration:underline;">browse</span>
        <br><small>Max 5 images • JPG/PNG/WebP/HEIC • auto-compressed to ≤1600px</small>
        <input type="file" id="sourceImages" accept="image/*,.heic,.heif" multiple hidden>
    </div>
    <div id="summaryBar" class="summary-bar" style="display:none;"></div>
    <div id="previewGrid" class="preview-grid"></div>

    <label>Prompt:</label>
    <textarea id="videoPrompt" rows="3" placeholder="Describe the video or motion..." style="width:100%;padding:10px;border-radius:8px;margin-bottom:10px;">Slow cinematic push-in. The young pregnant woman sits by the window holding the handwritten letter, gazing out at the 1980s housing project at sunset. She breathes softly, her eyes glistening with quiet hope and longing.</textarea>
    <br>
    <button id="generateVideoBtn" class="btn-primary" style="padding:10px 20px;">Generate 4 Videos</button>
</div>

<div id="videoLoading" style="display:none;margin:20px 0;background:#e9ecef;padding:15px;border-radius:8px;">
    <span id="loadingMsg">Generating 4 videos... This takes 2-5 minutes. Please do not close the page.</span>
    <div style="height:8px;background:#fff;border-radius:99px;overflow:hidden;margin-top:8px;">
        <div id="progressFill" style="height:100%;width:0%;background:#667eea;transition:width 0.3s;"></div>
    </div>
</div>

<div id="videoResult" style="display:none;margin-top:20px;">
    <h3>Generated Videos (compare 4)</h3>
    <div id="videoGrid" class="grid-4"></div>
    <button id="clearVideoBtn" class="btn-warning">Clear</button>
</div>

<script>
const MAX_IMAGES = 5, MAX_DIMENSION = 1600, JPEG_QUALITY = 0.82;
let uploadedFiles = [];
const dropZone = document.getElementById('dropZone');
const fileInput = document.getElementById('sourceImages');
const previewGrid = document.getElementById('previewGrid');
const summaryBar = document.getElementById('summaryBar');

function compressImage(file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const reader = new FileReader();
    reader.onload = () => {
      img.onload = () => {
        let { width, height } = img;
        if (width > MAX_DIMENSION || height > MAX_DIMENSION) {
          const ratio = Math.min(MAX_DIMENSION / width, MAX_DIMENSION / height);
          width = Math.round(width * ratio);
          height = Math.round(height * ratio);
        }
        const canvas = document.createElement('canvas');
        canvas.width = width; canvas.height = height;
        canvas.getContext('2d').drawImage(img, 0, 0, width, height);
        const mime = file.type === 'image/png' ? 'image/png' : 'image/jpeg';
        resolve({ dataUrl: canvas.toDataURL(mime, JPEG_QUALITY), mime });
      };
      img.onerror = reject;
      img.src = reader.result;
    };
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

async function addFiles(fileList) {
  const incoming = Array.from(fileList).filter(f => f.type.startsWith('image/') || /\\.(heic|heif)$/i.test(f.name));
  const slotsLeft = MAX_IMAGES - uploadedFiles.length;
  if (slotsLeft <= 0) { alert('Maximum 5 images'); return; }
  for (const file of incoming.slice(0, slotsLeft)) {
    try {
      const { dataUrl, mime } = await compressImage(file);
      uploadedFiles.push({
        name: file.name,
        originalSize: file.size,
        compressedSize: Math.round(dataUrl.length * 0.75),
        compressedDataUrl: dataUrl,
        mime
      });
    } catch(e) { console.error('Compress failed', e); }
  }
  renderPreviews();
}

function renderPreviews() {
  previewGrid.innerHTML = '';
  uploadedFiles.forEach((item, idx) => {
    const div = document.createElement('div');
    div.className = 'preview-item';
    div.innerHTML = `
      <img src="${item.compressedDataUrl}">
      <button class="remove-btn" data-idx="${idx}">&times;</button>
    `;
    previewGrid.appendChild(div);
  });
  previewGrid.querySelectorAll('.remove-btn').forEach(btn => {
    btn.onclick = (e) => {
      e.stopPropagation();
      uploadedFiles.splice(Number(btn.dataset.idx), 1);
      renderPreviews();
    };
  });
  if (uploadedFiles.length) {
    const totalOrig = uploadedFiles.reduce((s,f) => s + f.originalSize, 0);
    const totalComp = uploadedFiles.reduce((s,f) => s + f.compressedSize, 0);
    const pct = totalOrig ? Math.round(((totalOrig - totalComp) / totalOrig) * 100) : 0;
    summaryBar.style.display = 'block';
    summaryBar.textContent = `${uploadedFiles.length} image(s) ready • saved ${pct}% size`;
  } else {
    summaryBar.style.display = 'none';
  }
}

['dragenter','dragover'].forEach(evt => dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.add('dragover'); }));
['dragleave','drop'].forEach(evt => dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.remove('dragover'); }));
dropZone.addEventListener('drop', e => { if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files); });
dropZone.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', e => { addFiles(e.target.files); fileInput.value = ''; });

async function fetchWithRetry(url, options, maxRetries = 2) {
  for (let i = 0; i <= maxRetries; i++) {
    try {
      const r = await fetch(url, options);
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r;
    } catch(err) {
      if (i === maxRetries) throw err;
      await new Promise(res => setTimeout(res, 1000 * Math.pow(2, i)));
    }
  }
}

document.getElementById('generateVideoBtn').onclick = async function() {
  var prompt = document.getElementById('videoPrompt').value.trim();
  var model = document.getElementById('modelSelect').value;
  if (!prompt) { alert('Please enter a prompt'); return; }

  this.disabled = true;
  document.getElementById('videoLoading').style.display = 'block';
  document.getElementById('videoResult').style.display = 'none';
  document.getElementById('progressFill').style.width = '10%';
  document.getElementById('loadingMsg').textContent = uploadedFiles.length
    ? 'Uploading images & generating 4 videos... (2-5 min)'
    : 'Generating 4 videos... (2-5 min)';

  try {
    const response = await fetchWithRetry('/admin/generate_replicate_video', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      credentials: 'include',
      body: JSON.stringify({
        prompt: prompt,
        model: model,
        source_images: uploadedFiles.map(f => ({
          name: f.name,
          data: f.compressedDataUrl,
          mime: f.mime
        }))
      })
    });
    const data = await response.json();
    document.getElementById('progressFill').style.width = '100%';

    if (data.success && data.video_urls) {
      const grid = document.getElementById('videoGrid');
      grid.innerHTML = '';
      data.video_urls.forEach(url => {
        const video = document.createElement('video');
        video.src = url; video.controls = true; video.autoplay = true; video.loop = true;
        video.style.width = '100%'; video.style.borderRadius = '8px';
        grid.appendChild(video);
      });
      document.getElementById('videoResult').style.display = 'block';
    } else {
      alert('Error: ' + (data.error || 'No videos returned'));
    }
  } catch (err) {
    alert('Request failed: ' + err.message);
  } finally {
    this.disabled = false;
    document.getElementById('videoLoading').style.display = 'none';
  }
};

document.getElementById('clearVideoBtn').onclick = function() {
  document.getElementById('videoPrompt').value = '';
  document.getElementById('videoResult').style.display = 'none';
  document.getElementById('videoGrid').innerHTML = '';
  uploadedFiles = []; renderPreviews();
};
</script>
"""

# ========== ADMIN ROUTES ==========
@app.route('/admin', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST':
        pwd = request.form['password']
        if hashlib.sha256(pwd.encode()).hexdigest() == ADMIN_PASSWORD_HASH:
            session['admin'] = True
            return redirect(url_for('admin_dashboard'))
        return "Wrong password", 401
    return render_template_string(ADMIN_LOGIN_PAGE)

@app.route('/admin/dashboard')
def admin_dashboard():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT id, customer_email, customer_ideas, product_name, status, created_at FROM orders ORDER BY created_at DESC')
    orders_raw = c.fetchall()
    orders = []
    for order in orders_raw:
        c.execute('SELECT id, customer_idea, expanded_prompt, status, generated_image_url FROM order_items WHERE order_id = ?', (order[0],))
        items = c.fetchall()
        orders.append((order[0], order[1], order[2], order[3], order[4], order[5], items))
    conn.close()
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', DASHBOARD_CONTENT), orders=orders)

@app.route('/admin/quick_generate')
def quick_generate():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', QUICK_GENERATE_CONTENT))

@app.route('/admin/credits')
def admin_credits():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT c.customer_id, c.email, cr.balance, c.created_at FROM customers c JOIN credits cr ON c.id = cr.customer_id ORDER BY c.created_at DESC')
    customers = c.fetchall()
    conn.close()
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', CREDITS_CONTENT), customers=customers)

@app.route('/admin/video_replicate')
def admin_video_replicate():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', REPLICATE_VIDEO_CONTENT))

@app.route('/admin/expand_prompt', methods=['POST'])
def expand_prompt():
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.json
    customer_idea = data.get('customer_idea', '')
    expanded = f'High quality, detailed, photorealistic image: {customer_idea}. Professional lighting, sharp focus, 4K resolution.'
    return jsonify({'expanded_prompt': expanded})

@app.route('/admin/update_prompt', methods=['POST'])
def update_prompt():
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.json
    conn = get_db()
    conn.execute('UPDATE order_items SET expanded_prompt = ? WHERE id = ?', (data.get('expanded_prompt', ''), data.get('item_id')))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/admin/generate_single', methods=['POST'])
def generate_single():
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.json
    prompt = data.get('prompt', '')
    item_id = data.get('item_id')
    try:
        headers = {"Authorization": f"Bearer {REPLICATE_API_KEY}", "Content-Type": "application/json"}
        payload = {"input": {"prompt": prompt, "num_outputs": 1, "aspect_ratio": "1:1"}}
        resp = requests.post("https://api.replicate.com/v1/models/black-forest-labs/flux-schnell/predictions", json=payload, headers=headers, timeout=60)
        if resp.status_code not in (200, 201):
            return jsonify({'error': f'API error: {resp.status_code}'}), 500
        pred = resp.json()
        get_url = pred['urls']['get']
        for _ in range(30):
            time.sleep(2)
            result = requests.get(get_url, headers=headers).json()
            if result.get('status') == 'succeeded':
                output = result.get('output')
                image_url = output[0] if isinstance(output, list) else output
                conn = get_db()
                conn.execute('UPDATE order_items SET status = "generated", generated_image_url = ? WHERE id = ?', (image_url, item_id))
                conn.commit()
                conn.close()
                return jsonify({'success': True, 'image_url': image_url})
        return jsonify({'error': 'Timeout'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/quick_generate_api', methods=['POST'])
def quick_generate_api():
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.json
    prompt = data.get('prompt', '')
    if not prompt:
        return jsonify({'error': 'No prompt'}), 400
    try:
        headers = {"Authorization": f"Bearer {REPLICATE_API_KEY}", "Content-Type": "application/json"}
        payload = {"input": {"prompt": prompt, "num_outputs": 4, "aspect_ratio": "1:1"}}
        resp = requests.post("https://api.replicate.com/v1/models/black-forest-labs/flux-schnell/predictions", json=payload, headers=headers, timeout=60)
        if resp.status_code not in (200, 201):
            return jsonify({'error': f'Replicate API error: {resp.status_code} - {resp.text}'}), 500
        pred = resp.json()
        get_url = pred['urls']['get']
        for _ in range(45):
            time.sleep(2)
            result = requests.get(get_url, headers=headers).json()
            if result.get('status') == 'succeeded':
                output = result.get('output')
                urls = output if isinstance(output, list) else [output]
                return jsonify({'success': True, 'image_urls': urls})
            if result.get('status') == 'failed':
                return jsonify({'error': result.get('error', 'Failed')}), 500
        return jsonify({'error': 'Timeout'}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/generate_replicate_video', methods=['POST'])
def admin_generate_replicate_video():
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 401

    data = request.json or {}
    prompt = data.get('prompt', '').strip()
    model = data.get('model', 'wan')
    count = int(data.get('count', 1))
    source_images = data.get('source_images', [])

    if not prompt:
        return jsonify({'error': 'Prompt is required'}), 400

    image_data_uris = [img['data'] for img in source_images if img.get('data')]
    has_images = len(image_data_uris) > 0

    try:
        headers = {"Authorization": f"Bearer {REPLICATE_API_KEY}", "Content-Type": "application/json"}

        if has_images:
            first_image = image_data_uris[0]
            if model == 'veo':
                endpoint = "https://api.replicate.com/v1/models/google/veo-3-fast/predictions"
                base_payload = {"input": {"prompt": prompt, "image": first_image, "enhance_prompt": True, "duration": 8, "resolution": "720p", "aspect_ratio": "16:9"}}
            elif model == 'kling':
                endpoint = "https://api.replicate.com/v1/models/kwaivgi/kling-v2.1-master/predictions"
                base_payload = {"input": {"prompt": prompt, "start_image": first_image, "duration": 5, "aspect_ratio": "16:9"}}
            elif model == 'hailuo':
                endpoint = "https://api.replicate.com/v1/models/minimax/hailuo-02/predictions"
                base_payload = {"input": {"prompt": prompt, "first_frame_image": first_image, "duration": 6, "resolution": "768p"}}
            else:
                endpoint = "https://api.replicate.com/v1/models/wan-video/wan-2.2-i2v-fast/predictions"
                base_payload = {"input": {"prompt": prompt, "image": first_image, "num_frames": 81, "resolution": "720p", "go_fast": True, "aspect_ratio": "16:9", "frames_per_second": 16}}
        else:
            if model == 'veo':
                endpoint = "https://api.replicate.com/v1/models/google/veo-3-fast/predictions"
                base_payload = {"input": {"prompt": prompt, "enhance_prompt": True, "duration": 8, "resolution": "720p", "aspect_ratio": "16:9"}}
            elif model == 'kling':
                endpoint = "https://api.replicate.com/v1/models/kwaivgi/kling-v2.1-master/predictions"
                base_payload = {"input": {"prompt": prompt, "duration": 5, "aspect_ratio": "16:9"}}
            elif model == 'hailuo':
                endpoint = "https://api.replicate.com/v1/models/minimax/hailuo-02/predictions"
                base_payload = {"input": {"prompt": prompt, "duration": 6, "resolution": "768p"}}
            else:
                endpoint = "https://api.replicate.com/v1/models/wan-video/wan-2.2-t2v-fast/predictions"
                base_payload = {"input": {"prompt": prompt, "num_frames": 81, "resolution": "720p", "go_fast": True, "aspect_ratio": "16:9", "frames_per_second": 16}}

        video_urls = []

        try:
            payload = json.loads(json.dumps(base_payload))
            payload["input"]["num_outputs"] = count
            resp = requests.post(endpoint, json=payload, headers=headers, timeout=30)
            if resp.status_code not in (200, 201):
                raise Exception("num_outputs not supported")
            pred = resp.json()
            get_url = pred['urls']['get']
            for _ in range(90):
                time.sleep(2)
                result = requests.get(get_url, headers=headers).json()
                if result.get('status') == 'succeeded':
                    output = result.get('output')
                    if isinstance(output, list):
                        video_urls = [o if isinstance(o, str) else o.get('video_url') or o.get('url') for o in output]
                    elif isinstance(output, str):
                        video_urls = [output]
                    elif isinstance(output, dict):
                        video_urls = [output.get('video_url') or output.get('url')]
                    break
                if result.get('status') == 'failed':
                    raise Exception(result.get('error', 'Failed'))
            if not video_urls:
                raise Exception("No outputs")
        except Exception:
            video_urls = []
            pred_urls = []
            for _ in range(count):
                resp = requests.post(endpoint, json=base_payload, headers=headers, timeout=30)
                if resp.status_code not in (200, 201):
                    return jsonify({'error': f'Replicate API error: {resp.status_code} - {resp.text}'}), 500
                pred = resp.json()
                pred_urls.append(pred['urls']['get'])
            for get_url in pred_urls:
                for _ in range(90):
                    time.sleep(2)
                    result = requests.get(get_url, headers=headers).json()
                    if result.get('status') == 'succeeded':
                        output = result.get('output')
                        if isinstance(output, str):
                            video_urls.append(output)
                        elif isinstance(output, list) and output:
                            video_urls.append(output[0])
                        elif isinstance(output, dict):
                            video_urls.append(output.get('video_url') or output.get('url'))
                        break
                    if result.get('status') == 'failed':
                        break

        if not video_urls:
            return jsonify({'error': 'Timeout or generation failed'}), 500
        return jsonify({'success': True, 'video_urls': video_urls})

    except Exception as e:
        return jsonify({'error': str(e)}), 500

   body: JSON.stringify({
  prompt: prompt,
  model: model,
  count: parseInt(document.getElementById('countSelect').value),
  source_images: uploadedFiles.map(f => ({
    name: f.name,
    data: f.compressedDataUrl,
    mime: f.mime
  }))
})
   
        # ==========================================================
        # IMAGE-TO-VIDEO (I2V) when images are uploaded
        # ==========================================================
        if has_images:
            first_image = image_data_uris[0]  # primary keyframe
            if model == 'veo':
                # Veo 3 Fast supports image-to-video via image input
                endpoint = "https://api.replicate.com/v1/models/google/veo-3-fast/predictions"
                base_payload = {"input": {
                    "prompt": prompt,
                    "image": first_image,
                    "enhance_prompt": True,
                    "duration": 8,
                    "resolution": "720p",
                    "aspect_ratio": "16:9"
                }}
            elif model == 'kling':
                # Kling 2.1 image-to-video
                endpoint = "https://api.replicate.com/v1/models/kwaivgi/kling-v2.1-master/predictions"
                base_payload = {"input": {
                    "prompt": prompt,
                    "start_image": first_image,
                    "duration": 5,
                    "aspect_ratio": "16:9"
                }}
            elif model == 'hailuo':
                # Minimax Hailuo 02 image-to-video
                endpoint = "https://api.replicate.com/v1/models/minimax/hailuo-02/predictions"
                base_payload = {"input": {
                    "prompt": prompt,
                    "first_frame_image": first_image,
                    "duration": 6,
                    "resolution": "768p"
                }}
            else:
                # Wan 2.2 Image-to-Video
                endpoint = "https://api.replicate.com/v1/models/wan-video/wan-2.2-i2v-fast/predictions"
                base_payload = {"input": {
                    "prompt": prompt,
                    "image": first_image,
                    "num_frames": 81,
                    "resolution": "720p",
                    "go_fast": True,
                    "aspect_ratio": "16:9",
                    "frames_per_second": 16
                }}
        # ==========================================================
        # TEXT-TO-VIDEO (T2V) when no images uploaded
        # ==========================================================
        else:
            if model == 'veo':
                endpoint = "https://api.replicate.com/v1/models/google/veo-3-fast/predictions"
                base_payload = {"input": {"prompt": prompt, "enhance_prompt": True, "duration": 8, "resolution": "720p", "aspect_ratio": "16:9"}}
            elif model == 'kling':
                endpoint = "https://api.replicate.com/v1/models/kwaivgi/kling-v2.1-master/predictions"
                base_payload = {"input": {"prompt": prompt, "duration": 5, "aspect_ratio": "16:9"}}
            elif model == 'hailuo':
                endpoint = "https://api.replicate.com/v1/models/minimax/hailuo-02/predictions"
                base_payload = {"input": {"prompt": prompt, "duration": 6, "resolution": "768p"}}
            else:
                endpoint = "https://api.replicate.com/v1/models/wan-video/wan-2.2-t2v-fast/predictions"
                base_payload = {"input": {"prompt": prompt, "num_frames": 81, "resolution": "720p", "go_fast": True, "aspect_ratio": "16:9", "frames_per_second": 16}}

        video_urls = []

        # Try batching 4 in one prediction first
        try:
            payload = json.loads(json.dumps(base_payload))
           payload["input"]["num_outputs"] = count
            resp = requests.post(endpoint, json=payload, headers=headers, timeout=30)
            if resp.status_code not in (200, 201):
                raise Exception("num_outputs=4 not supported")
            pred = resp.json()
            get_url = pred['urls']['get']
            for _ in range(90):
                time.sleep(2)
                result = requests.get(get_url, headers=headers).json()
                if result.get('status') == 'succeeded':
                    output = result.get('output')
                    if isinstance(output, list):
                        video_urls = [o if isinstance(o, str) else o.get('video_url') or o.get('url') for o in output]
                    elif isinstance(output, str):
                        video_urls = [output]
                    elif isinstance(output, dict):
                        video_urls = [output.get('video_url') or output.get('url')]
                    break
                if result.get('status') == 'failed':
                    raise Exception(result.get('error', 'Failed'))
            if not video_urls:
                raise Exception("No outputs")
        except Exception:
            # Fallback: fire 4 individual predictions in parallel
            video_urls = []
            pred_urls = []
            for _ in range(count):
                resp = requests.post(endpoint, json=base_payload, headers=headers, timeout=30)
                if resp.status_code not in (200, 201):
                    return jsonify({'error': f'Replicate API error: {resp.status_code} - {resp.text}'}), 500
                pred = resp.json()
                pred_urls.append(pred['urls']['get'])
            for get_url in pred_urls:
                for _ in range(90):
                    time.sleep(2)
                    result = requests.get(get_url, headers=headers).json()
                    if result.get('status') == 'succeeded':
                        output = result.get('output')
                        if isinstance(output, str):
                            video_urls.append(output)
                        elif isinstance(output, list) and output:
                            video_urls.append(output[0])
                        elif isinstance(output, dict):
                            video_urls.append(output.get('video_url') or output.get('url'))
                        break
                    if result.get('status') == 'failed':
                        break

        if not video_urls:
            return jsonify({'error': 'Timeout or generation failed'}), 500

        return jsonify({'success': True, 'video_urls': video_urls})

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/mark_delivered', methods=['POST'])
def mark_delivered():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    order_id = request.form['order_id']
    conn = get_db()
    conn.execute('UPDATE orders SET status = "delivered" WHERE id = ?', (order_id,))
    conn.commit()
    conn.close()
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/logout')
def admin_logout():
    session.pop('admin', None)
    return redirect(url_for('admin_login'))

@app.route('/')
def index():
    return redirect(url_for('admin_login'))

@app.route('/health')
def health():
    return jsonify({
        'status': 'healthy',
        'replicate_api_configured': bool(REPLICATE_API_KEY),
        'admin_password_set': bool(os.environ.get("ADMIN_PASSWORD"))
    })

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000)
