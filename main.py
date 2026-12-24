from flask import Flask, request, render_template_string, redirect, url_for, session, jsonify
from flask_cors import CORS
import requests
import time
import sqlite3
import hashlib
import json
import stripe
import secrets
import random
import os
import uuid
import base64
from werkzeug.utils import secure_filename

app = Flask(__name__)

# ========== ENVIRONMENT VARIABLES ==========
REPLICATE_API_KEY = os.environ.get("REPLICATE_API_KEY") or os.environ.get("REPLICATE_API_TOKEN")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
ADMIN_PASSWORD_HASH = hashlib.sha256(os.environ.get("ADMIN_PASSWORD", "default").encode()).hexdigest()
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(16))

CORS(app, supports_credentials=True)

UPLOAD_FOLDER = os.path.join(os.getcwd(), "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ========== DATABASE SETUP ==========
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

# ========== HELPER FUNCTIONS ==========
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
    c.execute('INSERT INTO credits (customer_id, balance) VALUES (?, ?) ON CONFLICT(customer_id) DO UPDATE SET balance = balance + ?',
              (customer_id, amount, amount))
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
    c.execute('INSERT INTO user_credits (email, credits) VALUES (?, ?) ON CONFLICT(email) DO UPDATE SET credits = credits + ?',
              (email, amount, amount))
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

    c.execute('INSERT INTO orders (customer_id, customer_email, customer_ideas, product_name, status) VALUES (?, ?, ?, ?, ?)',
              (customer_id, email, ideas_json, product, 'pending'))
    order_id = c.lastrowid

    for idea in ideas:
        c.execute('INSERT INTO order_items (order_id, customer_idea) VALUES (?, ?)', (order_id, idea))

    conn.commit()
    conn.close()
    return jsonify({'success': True, 'order_id': order_id, 'image_count': len(ideas)})

# ========== STRIPE ==========
stripe.api_key = STRIPE_SECRET_KEY

@app.route('/create-checkout-session', methods=['POST'])
def create_checkout_session():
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
        .modal{display:none;position:fixed;z-index:1000;left:0;top:0;width:100%;height:100%;background-color:rgba(0,0,0,0.9)}
        .modal-content{margin:auto;display:block;max-width:90%;max-height:90%}
        .close{position:absolute;top:15px;right:35px;color:#f1f1f1;font-size:40px;cursor:pointer}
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
    <a href="/admin/logout" class="logout">Logout</a><div class="tabs">
    <a href="/admin/dashboard" class="tab">📋 Orders</a>
    <a href="/admin/quick_generate" class="tab">✨ Quick Generate</a>
    <a href="/admin/video_replicate" class="tab">🎬 AI Video Generator</a>
    <a href="/admin/credits" class="tab">💰 Credits</a>
    <a href="/admin/edit_image" class="tab">🖌️ Edit Image</a>
</div>
    <div class="tab-content">
        {% block content %}{% endblock %}
    </div>
</div>

<div id="imageModal" class="modal">
    <span class="close">&times;</span>
    <img class="modal-content" id="modalImage">
</div>

<script>
    var modal = document.getElementById('imageModal');
    var modalImg = document.getElementById('modalImage');
    var span = document.getElementsByClassName('close')[0];

    function showImage(url) {
        if(modal) { modal.style.display = 'block'; modalImg.src = url; }
    }
    if(span) span.onclick = function() { if(modal) modal.style.display = 'none'; };
    window.onclick = function(event) { if (event.target == modal) modal.style.display = 'none'; };

    function expandPrompt(orderId, itemId, customerIdea) {
        fetch('/admin/expand_prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ order_id: orderId, item_id: itemId, customer_idea: customerIdea })
        })
        .then(response => response.json())
        .then(data => {
            if (data.expanded_prompt) {
                document.getElementById(`prompt_${orderId}_${itemId}`).value = data.expanded_prompt;
                alert('Prompt expanded! Review and save.');
            } else { alert('Error: ' + data.error); }
        });
    }

    function updatePrompt(orderId, itemId) {
        var newPrompt = document.getElementById(`prompt_${orderId}_${itemId}`).value;
        fetch('/admin/update_prompt', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ order_id: orderId, item_id: itemId, expanded_prompt: newPrompt })
        })
        .then(response => response.json())
        .then(data => {
            if (data.success) alert('Prompt saved!');
            else alert('Error: ' + data.error);
        });
    }

    function generateImage(orderId, itemId) {
        var prompt = document.getElementById(`prompt_${orderId}_${itemId}`).value;
        if (!prompt) { alert('Please enter or expand a prompt first.'); return; }
        alert('Generating image. This may take 10-20 seconds.');
        fetch('/admin/generate_single', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            body: JSON.stringify({ order_id: orderId, item_id: itemId, prompt: prompt })
        })
        .then(response => response.json())
        .then(data => {
            if (data.success) { alert('Image generated!'); location.reload(); }
            else { alert('Error: ' + data.error); }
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
    <h3>Order #{{ order[0] }} – {{ order[3] }} <span style="color:{{ 'orange' if order[4]=='pending' else 'blue' }}">({{ order[4] }})</span></h3>
    <p><strong>Customer:</strong> {{ order[1] }}</p>
    <p><strong>Created:</strong> {{ order[5] }}</p>
    <h4>Images</h4>
    <table border="1" cellpadding="8" style="width:100%; border-collapse:collapse;">
        <thead>
            <tr><th>#</th><th>Customer Idea</th><th>Expanded Prompt</th><th>Status</th><th>Image</th><th>Actions</th></tr>
        </thead>
        <tbody>
        {% for item in order[6] %}
        <tr>
            <td>{{ loop.index }}</td>
            <td>{{ item[1] }}</td>
            <td><textarea id="prompt_{{ order[0] }}_{{ item[0] }}" rows="3" style="width:100%;">{{ item[2] or '' }}</textarea></td>
            <td class="status-{{ item[3] }}">{{ item[3] }}</td>
            <td>{% if item[4] %}<img src="{{ item[4] }}" class="image-thumb" onclick="showImage('{{ item[4] }}')">{% else %}No image{% endif %}</td>
            <td>
                <button class="btn-warning" onclick="expandPrompt({{ order[0] }}, {{ item[0] }}, '{{ item[1]|replace("'", "\\'") }}')">✨ Expand</button>
                <button class="btn-primary" onclick="updatePrompt({{ order[0] }}, {{ item[0] }})">💾 Save</button>
                <button class="btn-success" onclick="generateImage({{ order[0] }}, {{ item[0] }})">🎨 Generate</button>
                {% if item[4] %}<a href="{{ item[4] }}" download><button>📥 Download</button></a>{% endif %}
            </td>
        </tr>
        {% endfor %}
        </tbody>
    </table>
    <form method="post" action="/admin/mark_delivered">
        <input type="hidden" name="order_id" value="{{ order[0] }}">
        <button class="btn-primary" type="submit">✅ Mark Delivered</button>
    </form>
</div>
{% endfor %}
"""

QUICK_GENERATE_CONTENT = """
<h2>✨ Quick Generate – 4 images at once</h2>
<div style="margin-bottom:15px;">
    <input type="text" id="quickPrompt" placeholder="Enter prompt..." style="width:70%; padding:10px; border-radius:8px; margin-right:10px;">
    <select id="quickStyle" style="padding:10px; border-radius:8px;">
        <option value="">Default</option>
        <option value="realistic">Realistic</option>
        <option value="artistic">Artistic</option>
        <option value="cyberpunk">Cyberpunk</option>
        <option value="fantasy">Fantasy</option>
    </select>
    <button id="quickGenerateBtn" class="btn-primary" style="padding:10px 20px;">🎨 Generate 4 Images</button>
</div>
<div id="quickLoading" style="display:none; margin:20px 0;">Generating 4 images... (10-30 seconds)</div>
<div id="quickResult" style="display:none; margin-top:20px; text-align:center;">
    <div id="quickGrid" class="grid-4"></div>
    <button id="quickClearBtn" class="btn-warning">🗑 Clear</button>
</div>
<script>
    document.getElementById('quickGenerateBtn').onclick = async function() {
        var prompt = document.getElementById('quickPrompt').value;
        var style = document.getElementById('quickStyle').value;
        if (!prompt) { alert('Enter a prompt'); return; }
        if (style) prompt = prompt + " Style: " + style;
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
</script>
"""

CREDITS_CONTENT = """
<h2>💰 Customer Credits</h2>
<table border="1" cellpadding="8" style="width:100%; border-collapse:collapse;">
    <thead>
        <tr><th>Customer ID</th><th>Email</th><th>Credits</th><th>Created</th></tr>
    </thead>
    <tbody>
    {% for cust in customers %}
    <tr>
        <td>{{ cust[0] }}</td>
        <td>{{ cust[1] }}</td>
        <td>{{ cust[2] }}</td>
        <td>{{ cust[3] }}</td>
    </tr>
    {% endfor %}
    </tbody>
</table>
"""

REPLICATE_VIDEO_CONTENT = """
<h2>🎬 AI Video Generation – 4 videos at once</h2>
<p style="color:#666;">Generate 4 videos from text using different AI models. If Google Veo rejects your prompt, try Wan or Kling.</p>

<div style="margin-bottom:20px; padding:15px; background:#f0f7ff; border-radius:12px;">
    <h3>⚠️ Important Note</h3>
    <p>Google Veo has strict content filters. If you get a "sensitive content" error, try <strong>Wan 2.2</strong> or <strong>Kling 2.1</strong>.</p>
</div>

<div style="margin-bottom:15px;">
    <label>Select AI Model:</label>
    <select id="modelSelect" style="width:100%; padding:10px; border-radius:8px; margin-bottom:15px;">
        <option value="wan">🎬 Wan 2.2 (Recommended)</option>
        <option value="veo">🎥 Google Veo 3 (Strict filtering)</option>
        <option value="kling">🎞️ Kling 2.1</option>
        <option value="hailuo">🎨 Hailuo 02</option>
    </select>

    <label>Prompt:</label>
    <input type="text" id="videoPrompt" placeholder="Describe the video..." style="width:100%; padding:10px; border-radius:8px; margin-bottom:10px;">
    <br>
    <label>Text to overlay (bottom of video):</label>
    <input type="text" id="overlayText" placeholder="e.g., What Was Hidden. Disclosed." value="What Was Hidden. Disclosed." style="width:100%; padding:10px; border-radius:8px; margin-bottom:10px;">
    <br>
    <button id="generateVideoBtn" class="btn-primary" style="padding:10px 20px;">🎥 Generate 4 Videos</button>
</div>

<div id="videoLoading" style="display:none; margin:20px 0; background:#e9ecef; padding:15px; border-radius:8px;">
    🎬 Generating 4 videos... This takes 2-5 minutes. Please do not close the page.
</div>

<div id="videoResult" style="display:none; margin-top:20px;">
    <h3>Generated Videos (compare 4)</h3>
    <div id="videoGrid" class="grid-4"></div>
    <button id="clearVideoBtn" class="btn-warning">🗑 Clear</button>
</div>

<script>
    document.getElementById('generateVideoBtn').onclick = async function() {
        var prompt = document.getElementById('videoPrompt').value.trim();
        var overlayText = document.getElementById('overlayText').value;
        var model = document.getElementById('modelSelect').value;

        if (!prompt) { alert('Please enter a prompt'); return; }

        this.disabled = true;
        document.getElementById('videoLoading').style.display = 'block';
        document.getElementById('videoResult').style.display = 'none';

        try {
            const response = await fetch('/admin/generate_replicate_video', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                credentials: 'include',
                body: JSON.stringify({ prompt: prompt, model: model })
            });
            const data = await response.json();

            if (data.success && data.video_urls) {
                const grid = document.getElementById('videoGrid');
                grid.innerHTML = '';
                data.video_urls.forEach(url => {
                    const wrapper = document.createElement('div');
                    const video = document.createElement('video');
                    video.src = url;
                    video.controls = true;
                    video.autoplay = true;
                    video.loop = true;
                    video.style.width = '100%';
                    video.style.borderRadius = '8px';
                    const overlay = document.createElement('div');
                    overlay.innerText = overlayText;
                    overlay.style.cssText = 'position:relative; bottom:30px; text-align:center; color:white; text-shadow:1px 1px 0 black; font-size:14px; pointer-events:none;';
                    wrapper.appendChild(video);
                    wrapper.appendChild(overlay);
                    grid.appendChild(wrapper);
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
        document.getElementById('overlayText').value = 'What Was Hidden. Disclosed.';
        document.getElementById('videoResult').style.display = 'none';
        document.getElementById('videoGrid').innerHTML = '';
    };
</script>
"""

EDIT_IMAGE_CONTENT = """
<h2>🖌️ Edit Image</h2>
<p style="color:#666;">Upload a photo and describe what you want changed (e.g., "remove background", "make it look like a painting", "add sunglasses").</p>
<div style="margin-bottom:15px;">
    <input type="file" id="editFile" accept="image/*" style="margin-bottom:10px;">
    <br>
    <textarea id="editPrompt" rows="3" placeholder="Describe your edit..." style="width:100%; padding:10px; border-radius:8px;"></textarea>
    <br>
    <button id="editBtn" class="btn-primary" style="padding:10px 20px; margin-top:10px;">🖌️ Edit Image</button>
</div>
<div id="editLoading" style="display:none; margin:20px 0;">Editing image... (15–40 seconds)</div>
<div id="editResult" style="display:none; margin-top:20px; text-align:center;">
    <img id="editedImage" style="max-width:100%; border-radius:12px;">
    <div><a id="editDownloadLink" download><button class="btn-success">📥 Download Edited</button></a></div>
</div>
<script>
document.getElementById('editBtn').onclick = async function() {
    const fileInput = document.getElementById('editFile');
    const prompt = document.getElementById('editPrompt').value.trim();
    if (!fileInput.files.length) { alert('Choose an image first'); return; }
    if (!prompt) { alert('Enter an edit prompt'); return; }

    const formData = new FormData();
    formData.append('image', fileInput.files[0]);
    formData.append('prompt', prompt);

    this.disabled = true;
    document.getElementById('editLoading').style.display = 'block';
    document.getElementById('editResult').style.display = 'none';

    try {
        const resp = await fetch('/admin/edit_image', {
            method: 'POST',
            body: formData,
            credentials: 'include'
        });
        const data = await resp.json();
        if (data.success) {
            document.getElementById('editedImage').src = data.image_url;
            document.getElementById('editDownloadLink').href = data.image_url;
            document.getElementById('editResult').style.display = 'block';
        } else {
            alert('Error: ' + data.error);
        }
    } catch (err) {
        alert('Request failed: ' + err.message);
    } finally {
        this.disabled = false;
        document.getElementById('editLoading').style.display = 'none';
    }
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
    c.execute('''SELECT c.customer_id, c.email, cr.balance, c.created_at FROM customers c JOIN credits cr ON c.id = cr.customer_id ORDER BY c.created_at DESC''')
    customers = c.fetchall()
    conn.close()
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', CREDITS_CONTENT), customers=customers)

@app.route('/admin/video_replicate')
def admin_video_replicate():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', REPLICATE_VIDEO_CONTENT))

@app.route('/admin/edit_image')
def admin_edit_image():
    if not session.get('admin'):
        return redirect(url_for('admin_login'))
    return render_template_string(ADMIN_BASE.replace('{% block content %}{% endblock %}', EDIT_IMAGE_CONTENT))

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
        resp = requests.post(
            "https://api.replicate.com/v1/models/black-forest-labs/flux-schnell/predictions",
            json=payload, headers=headers, timeout=60
        )
        if resp.status_code not in (200, 201):
            return jsonify({'error': f'API error: {resp.status_code} - {resp.text}'}), 500
        pred = resp.json()
        get_url = pred['urls']['get']
        for _ in range(30):
            time.sleep(2)
            result = requests.get(get_url, headers=headers).json()
            if result['status'] == 'succeeded':
                output = result.get('output')
                image_url = output[0] if isinstance(output, list) else output
                conn = get_db()
                conn.execute('UPDATE order_items SET status = "generated", generated_image_url = ? WHERE id = ?', (image_url, item_id))
                conn.commit()
                conn.close()
                return jsonify({'success': True, 'image_url': image_url})
            if result['status'] == 'failed':
                return jsonify({'error': result.get('error', 'Generation failed')}), 500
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
        resp = requests.post(
            "https://api.replicate.com/v1/models/black-forest-labs/flux-schnell/predictions",
            json=payload, headers=headers, timeout=60
        )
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
    data = request.json
    prompt = data.get('prompt', '').strip()
    model = data.get('model', 'wan')
    if not prompt:
        return jsonify({'error': 'Prompt is required'}), 400

    try:
        headers = {"Authorization": f"Bearer {REPLICATE_API_KEY}", "Content-Type": "application/json"}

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
            payload["input"]["num_outputs"] = 4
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
            video_urls = []
            pred_urls = []
            for i in range(4):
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

@app.route('/admin/edit_image', methods=['POST'])
def edit_image():
    if not session.get('admin'):
        return jsonify({'error': 'Unauthorized'}), 401

    if 'image' not in request.files:
        return jsonify({'error': 'No image uploaded'}), 400

    file = request.files['image']
    prompt = request.form.get('prompt', '').strip()
    if not prompt:
        return jsonify({'error': 'Edit prompt required'}), 400
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    filename = secure_filename(f"{uuid.uuid4().hex}_{file.filename}")
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    try:
        with open(filepath, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        mime = file.mimetype or "image/jpeg"
        image_data_uri = f"data:{mime};base64,{b64}"

        headers = {
            "Authorization": f"Bearer {REPLICATE_API_KEY}",
            "Content-Type": "application/json"
        }

        payload = {
            "input": {
                "prompt": prompt,
                "input_image": image_data_uri,
                "aspect_ratio": "match_input_image",
                "output_format": "jpg"
            }
        }

        resp = requests.post(
            "https://api.replicate.com/v1/models/black-forest-labs/flux-kontext-pro/predictions",
            json=payload, headers=headers, timeout=60
        )
        if resp.status_code not in (200, 201):
            return jsonify({'error': f'Replicate error: {resp.status_code} - {resp.text}'}), 500

        pred = resp.json()
        get_url = pred['urls']['get']

        for _ in range(45):
            time.sleep(2)
            result = requests.get(get_url, headers=headers).json()
            status = result.get('status')
            if status == 'succeeded':
                output = result.get('output')
                image_url = output[0] if isinstance(output, list) else output
                return jsonify({'success': True, 'image_url': image_url})
            if status == 'failed':
                return jsonify({'error': f"Failed: {result.get('error')}"}), 500

        return jsonify({'error': 'Timeout'}), 504

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/mark_delivered', methods=['POST'])
def admin_mark_delivered():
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

# ========== PUBLIC ROUTES ==========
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
