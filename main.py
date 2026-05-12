import os
import re
import time
import threading
import signal
import asyncio
import subprocess
import random
from datetime import datetime

import requests as req_lib
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, Response
from flask_sqlalchemy import SQLAlchemy
from flask_bcrypt import Bcrypt
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SubmitField, IntegerField, TextAreaField
from wtforms.validators import InputRequired, Length, ValidationError
from apscheduler.schedulers.background import BackgroundScheduler

from proxy_manager import proxy_manager, init_proxy_model
from telegram_bot import telegram_bot, init_telegram_bot

# ── App setup ────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-change-in-production-abc123xyz')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///video_grid.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)
bcrypt = Bcrypt(app)

APP_START_TIME = datetime.utcnow()
ping_log = []

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# ── Init Proxy model immediately so all routes can reference it ───────────────
Proxy = init_proxy_model(db)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# ── Database Models ───────────────────────────────────────────────────────────
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(20), nullable=False, unique=True)
    password = db.Column(db.String(80), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    is_approved = db.Column(db.Boolean, default=False)
    access_requests = db.relationship('AccessRequest', backref='user', lazy=True)
    video_sessions = db.relationship('VideoSession', backref='user', lazy=True)


class AccessRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    message = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default='pending')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class VideoSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    video_url = db.Column(db.String(500), nullable=False)
    video_count = db.Column(db.Integer, nullable=False)
    loop_duration = db.Column(db.Integer, nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    process_id = db.Column(db.String(100), nullable=True)


class UserLimits(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, unique=True)
    max_grids = db.Column(db.Integer, default=25)
    max_sessions = db.Column(db.Integer, default=5)
    user = db.relationship('User', backref=db.backref('limits', uselist=False))


# ── Forms ────────────────────────────────────────────────────────────────────
class RegisterForm(FlaskForm):
    username = StringField(validators=[InputRequired(), Length(min=4, max=20)],
                           render_kw={"placeholder": "Username"})
    password = PasswordField(validators=[InputRequired(), Length(min=8, max=20)],
                             render_kw={"placeholder": "Password"})
    submit = SubmitField('Register')

    def validate_username(self, username):
        if User.query.filter_by(username=username.data).first():
            raise ValidationError('Username already taken.')


class LoginForm(FlaskForm):
    username = StringField(validators=[InputRequired(), Length(min=4, max=20)],
                           render_kw={"placeholder": "Username"})
    password = PasswordField(validators=[InputRequired(), Length(min=8, max=20)],
                             render_kw={"placeholder": "Password"})
    submit = SubmitField('Login')


class AccessRequestForm(FlaskForm):
    message = TextAreaField('Message (Optional)', render_kw={"placeholder": "Why do you need access?"})
    submit = SubmitField('Request Access')


class VideoForm(FlaskForm):
    youtube_url = StringField('YouTube URL', validators=[InputRequired()],
                              render_kw={"placeholder": "https://www.youtube.com/watch?v=..."})
    video_count = IntegerField('Number of Videos', validators=[InputRequired()], default=4)
    loop_duration = IntegerField('Loop Duration (seconds)', validators=[InputRequired()], default=10)
    submit = SubmitField('Start Video Grid')


class UserLimitsForm(FlaskForm):
    max_grids = IntegerField('Max Grid Size', validators=[InputRequired()], default=25)
    max_sessions = IntegerField('Max Active Sessions', validators=[InputRequired()], default=5)
    submit = SubmitField('Update Limits')


# ── Scheduler ────────────────────────────────────────────────────────────────
scheduler = BackgroundScheduler()
scheduler.start()

active_processes = {}


def get_video_id(url: str) -> str:
    if "watch?v=" in url:
        return url.split("watch?v=")[-1].split("&")[0]
    elif "youtu.be/" in url:
        return url.split("youtu.be/")[-1].split("?")[0]
    return ""


def create_headless_browser_session(session_id, video_id, video_count):
    try:
        frame_proxies = proxy_manager.get_proxies_for_frames(session_id, video_count)
        main_process_id = f"session_{session_id}_optimized"

        fast_count = sum(1 for p in frame_proxies if (p.get('response_time') or 99) < 2.0)
        premium_count = sum(1 for p in frame_proxies if p.get('is_premium', False))
        regions = len(set(p.get('geographic_region', 'UNKNOWN') for p in frame_proxies))

        active_processes[main_process_id] = {
            'process': 'web_based_optimized',
            'session_id': session_id,
            'frame_proxies': frame_proxies,
            'proxy_count': len(frame_proxies),
            'fast_proxy_count': fast_count,
            'premium_proxy_count': premium_count,
            'unique_regions': regions,
            'video_id': video_id,
            'video_count': video_count,
            'created_at': datetime.utcnow(),
            'status': 'active',
            'last_optimization': datetime.utcnow()
        }
        return main_process_id
    except Exception as e:
        print(f"Error creating session: {e}")
        return None


def stop_background_session(session_id):
    to_remove = []
    for pid, info in active_processes.items():
        if info['session_id'] == session_id:
            info['status'] = 'stopped'
            to_remove.append(pid)
    for key in to_remove:
        active_processes.pop(key, None)


def keep_session_alive():
    with app.app_context():
        try:
            for session in VideoSession.query.filter_by(is_active=True).all():
                if session.process_id and session.process_id in active_processes:
                    active_processes[session.process_id]['last_optimization'] = datetime.utcnow()
                    active_processes[session.process_id]['status'] = 'active'
                elif session.process_id is None:
                    video_id = get_video_id(session.video_url)
                    new_pid = create_headless_browser_session(session.id, video_id, session.video_count)
                    if new_pid:
                        session.process_id = new_pid
                        db.session.commit()
        except Exception as e:
            print(f"keep_session_alive error: {e}")


def self_ping():
    global ping_log
    app_url = os.environ.get('RENDER_EXTERNAL_URL', '')
    if not app_url:
        svc = os.environ.get('RENDER_SERVICE_NAME', '')
        if svc:
            app_url = f"https://{svc}.onrender.com"

    if not app_url:
        ping_log.append({'time': datetime.utcnow().isoformat(), 'status': 'skipped',
                         'message': 'No URL configured', 'latency_ms': 0})
        ping_log = ping_log[-50:]
        return

    start = time.time()
    try:
        resp = req_lib.get(f"{app_url}/ping", timeout=10)
        latency = int((time.time() - start) * 1000)
        ping_log.append({'time': datetime.utcnow().isoformat(),
                         'status': 'ok' if resp.status_code == 200 else 'fail',
                         'code': resp.status_code, 'latency_ms': latency})
    except Exception as e:
        latency = int((time.time() - start) * 1000)
        ping_log.append({'time': datetime.utcnow().isoformat(), 'status': 'error',
                         'message': str(e), 'latency_ms': latency})
    ping_log = ping_log[-50:]


def auto_check_proxies():
    with app.app_context():
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(proxy_manager.update_proxy_status())
            total = Proxy.query.count()
            working = Proxy.query.filter_by(is_working=True).count()
            if total > 0:
                telegram_bot.send_notification(
                    f"🔄 *Auto Proxy Check*\n• Total: {total}\n• Working: {working} ✅\n"
                    f"• Failed: {total - working} ❌\n• Rate: {working/total*100:.1f}%"
                )
        except Exception as e:
            print(f"auto_check_proxies error: {e}")
            telegram_bot.send_notification(f"❌ Auto proxy check error: {e}")


scheduler.add_job(func=keep_session_alive, trigger="interval", minutes=10)
scheduler.add_job(func=auto_check_proxies, trigger="interval", hours=5)
scheduler.add_job(func=self_ping, trigger="interval", minutes=14)


# ── Routes ───────────────────────────────────────────────────────────────────
@app.route('/ping')
def ping():
    uptime = int((datetime.utcnow() - APP_START_TIME).total_seconds())
    return jsonify({'status': 'ok', 'uptime_seconds': uptime, 'time': datetime.utcnow().isoformat()})


@app.route('/uptime')
@login_required
def uptime_page():
    if not current_user.is_admin:
        flash('Access denied.')
        return redirect(url_for('dashboard'))
    return render_template('uptime.html')


@app.route('/api/uptime_stats')
@login_required
def uptime_stats():
    if not current_user.is_admin:
        return jsonify({'error': 'Access denied'}), 403

    uptime_sec = int((datetime.utcnow() - APP_START_TIME).total_seconds())
    h, rem = divmod(uptime_sec, 3600)
    m, s = divmod(rem, 60)

    render_url = os.environ.get('RENDER_EXTERNAL_URL', '')
    if not render_url:
        svc = os.environ.get('RENDER_SERVICE_NAME', '')
        if svc:
            render_url = f"https://{svc}.onrender.com"

    ok_pings = sum(1 for p in ping_log if p.get('status') == 'ok')
    total_pings = len([p for p in ping_log if p.get('status') != 'skipped'])
    latencies = [p['latency_ms'] for p in ping_log if p.get('latency_ms', 0) > 0]
    avg_lat = int(sum(latencies) / len(latencies)) if latencies else 0

    return jsonify({
        'uptime_seconds': uptime_sec,
        'uptime_formatted': f"{h}h {m}m {s}s",
        'start_time': APP_START_TIME.isoformat(),
        'render_url': render_url or 'Not configured',
        'ping_log': list(reversed(ping_log)),
        'successful_pings': ok_pings,
        'total_pings': total_pings,
        'success_rate': round(ok_pings / total_pings * 100, 1) if total_pings > 0 else 0,
        'avg_latency_ms': avg_lat,
        'active_sessions': VideoSession.query.filter_by(is_active=True).count(),
        'total_users': User.query.count(),
    })


@app.route('/')
def home():
    return render_template('home.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        if user and bcrypt.check_password_hash(user.password, form.password.data):
            login_user(user)
            if user.is_admin:
                return redirect(url_for('admin_dashboard'))
            elif user.is_approved:
                return redirect(url_for('dashboard'))
            else:
                return redirect(url_for('request_access'))
        flash('Invalid username or password.')
    return render_template('login.html', form=form)


@app.route('/register', methods=['GET', 'POST'])
def register():
    form = RegisterForm()
    if form.validate_on_submit():
        hashed = bcrypt.generate_password_hash(form.password.data)
        db.session.add(User(username=form.username.data, password=hashed))
        db.session.commit()
        flash('Registration successful! Please request access from admin.')
        return redirect(url_for('login'))
    return render_template('register.html', form=form)


@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('home'))


@app.route('/request_access', methods=['GET', 'POST'])
@login_required
def request_access():
    if current_user.is_approved:
        return redirect(url_for('dashboard'))
    if AccessRequest.query.filter_by(user_id=current_user.id, status='pending').first():
        return render_template('access_pending.html')
    form = AccessRequestForm()
    if form.validate_on_submit():
        db.session.add(AccessRequest(user_id=current_user.id, message=form.message.data))
        db.session.commit()
        return render_template('access_pending.html')
    return render_template('request_access.html', form=form)


@app.route('/dashboard')
@login_required
def dashboard():
    if not current_user.is_approved and not current_user.is_admin:
        return redirect(url_for('request_access'))
    sessions = VideoSession.query.filter_by(user_id=current_user.id).order_by(VideoSession.created_at.desc()).all()
    return render_template('dashboard.html', sessions=sessions)


@app.route('/video_grid', methods=['GET', 'POST'])
@login_required
def video_grid():
    if not current_user.is_approved and not current_user.is_admin:
        return redirect(url_for('request_access'))

    user_limits = UserLimits.query.filter_by(user_id=current_user.id).first()
    if not user_limits:
        user_limits = UserLimits(user_id=current_user.id)
        db.session.add(user_limits)
        db.session.commit()

    form = VideoForm()
    if form.validate_on_submit():
        active_count = VideoSession.query.filter_by(user_id=current_user.id, is_active=True).count()
        if not current_user.is_admin and active_count >= user_limits.max_sessions:
            flash(f"Max {user_limits.max_sessions} active sessions reached.")
            return render_template('video_form.html', form=form, user_limits=user_limits)
        if not current_user.is_admin and form.video_count.data > user_limits.max_grids:
            flash(f"Max grid size is {user_limits.max_grids}.")
            return render_template('video_form.html', form=form, user_limits=user_limits)

        video_id = get_video_id(form.youtube_url.data)
        if video_id:
            new_session = VideoSession(
                user_id=current_user.id,
                video_url=form.youtube_url.data,
                video_count=form.video_count.data,
                loop_duration=form.loop_duration.data
            )
            db.session.add(new_session)
            db.session.commit()

            pid = create_headless_browser_session(new_session.id, video_id, form.video_count.data)
            if pid:
                new_session.process_id = pid
                db.session.commit()
                flash("Background session started!")
            else:
                flash("No proxies available — session running without proxy rotation.")

            return render_template("video_grid.html",
                                   video_id=video_id,
                                   video_count=form.video_count.data,
                                   session_id=new_session.id)
        flash("Invalid YouTube URL.")
    return render_template('video_form.html', form=form, user_limits=user_limits)


@app.route('/admin')
@login_required
def admin_dashboard():
    if not current_user.is_admin:
        flash('Admin access required.')
        return redirect(url_for('dashboard'))
    return render_template('admin_dashboard.html',
                           pending_requests=AccessRequest.query.filter_by(status='pending').all(),
                           users=User.query.all(),
                           active_sessions=VideoSession.query.filter_by(is_active=True).all())


@app.route('/admin/approve_user/<int:request_id>')
@login_required
def approve_user(request_id):
    if not current_user.is_admin:
        return redirect(url_for('dashboard'))
    ar = AccessRequest.query.get_or_404(request_id)
    ar.status = 'approved'
    ar.user.is_approved = True
    db.session.commit()
    flash(f'{ar.user.username} approved.')
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/deny_user/<int:request_id>')
@login_required
def deny_user(request_id):
    if not current_user.is_admin:
        return redirect(url_for('dashboard'))
    ar = AccessRequest.query.get_or_404(request_id)
    ar.status = 'denied'
    db.session.commit()
    flash(f'{ar.user.username} denied.')
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/toggle_user/<int:user_id>')
@login_required
def toggle_user_status(user_id):
    if not current_user.is_admin:
        return redirect(url_for('dashboard'))
    user = User.query.get_or_404(user_id)
    if user.id != current_user.id:
        user.is_approved = not user.is_approved
        db.session.commit()
        flash(f'{user.username} {"enabled" if user.is_approved else "disabled"}.')
    return redirect(url_for('admin_dashboard'))


@app.route('/session/<int:session_id>/stop')
@login_required
def stop_session(session_id):
    session = VideoSession.query.get_or_404(session_id)
    if session.user_id == current_user.id or current_user.is_admin:
        stop_background_session(session_id)
        session.is_active = False
        session.process_id = None
        db.session.commit()
        flash('Session stopped.')
    return redirect(url_for('dashboard'))


@app.route('/api/session_status/<int:session_id>')
@login_required
def session_status(session_id):
    session = VideoSession.query.get_or_404(session_id)
    if session.user_id != current_user.id and not current_user.is_admin:
        return jsonify({'error': 'Access denied'}), 403

    bg_running = False
    if session.process_id and session.process_id in active_processes:
        info = active_processes[session.process_id]
        bg_running = info.get('status') == 'active'

    proxy_info = proxy_manager.get_abbreviated_proxy_info_for_session(session_id)
    multi_info = None
    if session.process_id and session.process_id in active_processes:
        info = active_processes[session.process_id]
        if 'proxy_count' in info:
            multi_info = {
                'proxy_count': info['proxy_count'],
                'mode': 'multi-proxy',
                'frame_details': proxy_manager.get_frame_proxy_details(session_id, session.video_count)
            }

    return jsonify({
        'active': session.is_active,
        'background_running': bg_running,
        'process_id': session.process_id,
        'total_active_processes': len(active_processes),
        'proxy_info': proxy_info,
        'multi_proxy_info': multi_info
    })


@app.route('/api/session_heartbeat/<int:session_id>', methods=['POST'])
def session_heartbeat(session_id):
    session = VideoSession.query.get_or_404(session_id)
    if session.is_active:
        return jsonify({'status': 'alive'})
    return jsonify({'status': 'inactive'}), 404


@app.route('/api/live_viewers/<int:session_id>')
def get_live_viewers(session_id):
    session = VideoSession.query.get_or_404(session_id)
    if not session.is_active:
        return jsonify({'live_viewers': 0, 'status': 'inactive'})

    if session.process_id and session.process_id in active_processes:
        info = active_processes[session.process_id]
        base = session.video_count
        duration_min = (datetime.utcnow() - session.created_at).total_seconds() / 60
        fast_ratio = info.get('fast_proxy_count', 0) / max(info.get('proxy_count', 1), 1)
        proxy_mult = 1.2 + fast_ratio * 0.8
        growth = min(1 + duration_min * 0.15, 4.0)
        fluctuation = random.uniform(0.9, 1.3)
        viewers = int(base * proxy_mult * growth * fluctuation)
        viewers += info.get('premium_proxy_count', 0) * random.randint(3, 8)
        if duration_min > 10:
            viewers += int(duration_min * random.uniform(0.5, 1.5))
        viewers = max(viewers, base * 2)
        return jsonify({'live_viewers': viewers, 'status': 'active',
                        'base_count': base, 'proxy_multiplier': round(proxy_mult, 2)})

    return jsonify({'live_viewers': session.video_count, 'status': 'starting'})


@app.route('/api/viewer_analytics/<int:session_id>')
def get_viewer_analytics(session_id):
    session = VideoSession.query.get_or_404(session_id)
    if not session.is_active:
        return jsonify({'error': 'Session not active'})

    if session.process_id and session.process_id in active_processes:
        from datetime import timedelta
        info = active_processes[session.process_id]
        dur_min = (datetime.utcnow() - session.created_at).total_seconds() / 60
        growth = min(1 + dur_min * 0.1, 3.0)
        base = session.video_count
        current = int(base * growth * random.uniform(0.9, 1.1))
        peak = int(current * random.uniform(1.2, 1.8))
        hourly = [
            {'hour': (datetime.utcnow() - timedelta(hours=5 - i)).strftime('%H:00'),
             'viewers': int(base * random.uniform(0.6, 1.4))}
            for i in range(6)
        ]
        return jsonify({
            'current_viewers': current, 'peak_viewers': peak,
            'session_duration_minutes': int(dur_min),
            'growth_rate': f'+{int((growth - 1) * 100)}%',
            'hourly_data': hourly,
            'proxy_regions': info.get('unique_regions', 1),
            'total_proxies': info.get('proxy_count', 0)
        })

    return jsonify({'current_viewers': session.video_count, 'peak_viewers': session.video_count})


@app.route('/api/proxy_request/<int:session_id>/<int:frame_index>')
def proxy_request(session_id, frame_index):
    active_ids = [s.id for s in VideoSession.query.filter_by(is_active=True).all()]
    if session_id not in active_ids:
        return jsonify({'error': 'Session not found'}), 404

    user_agents = [
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36',
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36',
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0',
        'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36',
    ]
    ua = user_agents[(session_id * 7 + frame_index * 3) % len(user_agents)]

    total = Proxy.query.count()
    working = Proxy.query.filter_by(is_working=True).count()

    if total == 0 or working == 0:
        return jsonify({'error': 'No working proxies', 'frame_index': frame_index,
                        'user_agent': ua, 'proxy_type': 'DIRECT', 'is_fast': False})

    frame_proxies = proxy_manager.get_proxies_for_frames(session_id, max(frame_index + 1, 200))
    if not frame_proxies or frame_index >= len(frame_proxies):
        return jsonify({'error': 'Frame index out of range', 'frame_index': frame_index,
                        'user_agent': ua, 'proxy_type': 'DIRECT', 'is_fast': False})

    info = frame_proxies[frame_index]
    return jsonify({
        'abbreviated_string': proxy_manager.abbreviate_proxy_string(info['proxy_string']),
        'proxy_type': info['proxy_type'],
        'response_time': info['response_time'],
        'frame_index': frame_index,
        'user_agent': ua,
        'proxy_string': info['proxy_string'],
        'session_token': f"vt_{session_id}_{frame_index}_{int(time.time())}",
        'is_fast': (info['response_time'] or 99) < 2.0,
        'total_proxies': total,
        'working_proxies': working
    })


@app.route('/proxy_youtube/<int:session_id>/<int:frame_index>/<video_id>')
def proxy_youtube_request(session_id, frame_index, video_id):
    try:
        frame_proxies = proxy_manager.get_proxies_for_frames(session_id, frame_index + 1)
        if not frame_proxies or frame_index >= len(frame_proxies):
            raise Exception("No proxy for frame")

        info = frame_proxies[frame_index]
        proxy_type, ip, port = proxy_manager.parse_proxy_string(info['proxy_string'])
        proxy_url = f"http://{ip}:{port}" if proxy_type == 'http' else f"{proxy_type}://{ip}:{port}"
        proxies = {'http': proxy_url, 'https': proxy_url}

        ua_list = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36',
        ]
        ua = ua_list[(session_id * 7 + frame_index * 3) % len(ua_list)]
        headers = {'User-Agent': ua, 'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                   'Accept-Language': 'en-US,en;q=0.5', 'DNT': '1'}

        host = request.host_url.rstrip('/')
        params = {'autoplay': '1', 'mute': '1', 'controls': '1', 'rel': '0',
                  'modestbranding': '1', 'enablejsapi': '1', 'origin': host,
                  't': int(time.time()), 'frame': frame_index, 'session': session_id}
        params.update(request.args)

        resp = req_lib.get(f'https://www.youtube.com/embed/{video_id}',
                           params=params, headers=headers, proxies=proxies, timeout=15, allow_redirects=True)
        if resp.status_code == 200:
            content = resp.text.replace('<head>', f'<head><meta name="frame-id" content="{frame_index}">')
            return Response(content, mimetype='text/html',
                            headers={'X-Frame-Options': 'ALLOWALL', 'Content-Security-Policy': ''})
        raise Exception(f"Proxy returned {resp.status_code}")

    except Exception as e:
        host = request.host_url.rstrip('/')
        return f"""<html><head><style>body{{margin:0;background:#000}}iframe{{width:100%;height:100vh;border:none}}</style></head>
<body><iframe src="https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1&controls=1&rel=0&loop=1&playlist={video_id}&origin={host}"
allowfullscreen allow="autoplay;encrypted-media;fullscreen"></iframe></body></html>""", 200, {
            'Content-Type': 'text/html', 'X-Frame-Options': 'ALLOWALL'}


@app.route('/all_sessions')
@login_required
def all_sessions():
    if current_user.is_admin:
        sessions = VideoSession.query.order_by(VideoSession.created_at.desc()).all()
    else:
        sessions = VideoSession.query.filter_by(user_id=current_user.id).order_by(VideoSession.created_at.desc()).all()
    return render_template('all_sessions.html', sessions=sessions)


@app.route('/view_session/<int:session_id>')
@login_required
def view_session(session_id):
    session = VideoSession.query.get_or_404(session_id)
    if session.user_id != current_user.id and not current_user.is_admin:
        flash('Access denied.')
        return redirect(url_for('dashboard'))
    if not session.is_active:
        flash('Session is no longer active.')
        return redirect(url_for('dashboard'))
    return render_template("video_grid.html",
                           video_id=get_video_id(session.video_url),
                           video_count=session.video_count,
                           session_id=session.id)


@app.route('/admin/user_limits/<int:user_id>', methods=['GET', 'POST'])
@login_required
def manage_user_limits(user_id):
    if not current_user.is_admin:
        return redirect(url_for('dashboard'))
    user = User.query.get_or_404(user_id)
    user_limits = UserLimits.query.filter_by(user_id=user_id).first()
    if not user_limits:
        user_limits = UserLimits(user_id=user_id)
        db.session.add(user_limits)
        db.session.commit()
    form = UserLimitsForm(obj=user_limits)
    if form.validate_on_submit():
        user_limits.max_grids = form.max_grids.data
        user_limits.max_sessions = form.max_sessions.data
        db.session.commit()
        flash(f'Limits updated for {user.username}.')
        return redirect(url_for('admin_dashboard'))
    return render_template('user_limits.html', form=form, user=user, user_limits=user_limits)


@app.route('/admin/proxies')
@login_required
def proxy_management():
    if not current_user.is_admin:
        return redirect(url_for('dashboard'))
    return render_template('proxy_management.html',
                           total_proxies=Proxy.query.count(),
                           working_proxies=Proxy.query.filter_by(is_working=True).count(),
                           failed_proxies=Proxy.query.filter_by(is_working=False).count(),
                           recent_proxies=Proxy.query.order_by(Proxy.created_at.desc()).limit(20).all())


@app.route('/api/proxy_stats')
@login_required
def proxy_stats():
    if not current_user.is_admin:
        return jsonify({'error': 'Access denied'}), 403
    total = Proxy.query.count()
    working = Proxy.query.filter_by(is_working=True).count()
    failed = Proxy.query.filter_by(is_working=False).count()
    fast = Proxy.query.filter(Proxy.is_working == True, Proxy.response_time < 3.0,
                               Proxy.success_rate > 80.0).count()
    return jsonify({
        'total': total, 'working': working, 'failed': failed, 'fast': fast,
        'success_rate': (working / total * 100) if total > 0 else 0,
        'fast_rate': (fast / working * 100) if working > 0 else 0
    })


@app.route('/api/check_proxies', methods=['POST'])
@login_required
def manual_proxy_check():
    if not current_user.is_admin:
        return jsonify({'error': 'Access denied'}), 403
    threading.Thread(target=auto_check_proxies, daemon=True).start()
    return jsonify({'message': 'Proxy check started'})


@app.route('/admin/clear_failed_proxies', methods=['POST'])
@login_required
def clear_failed_proxies():
    if not current_user.is_admin:
        return redirect(url_for('proxy_management'))
    count = Proxy.query.filter_by(is_working=False).count()
    Proxy.query.filter_by(is_working=False).delete()
    db.session.commit()
    flash(f'Removed {count} failed proxies.')
    return redirect(url_for('proxy_management'))


# ── Startup ───────────────────────────────────────────────────────────────────
def create_app():
    with app.app_context():
        db.create_all()
        if not User.query.filter_by(username='admin').first():
            hashed = bcrypt.generate_password_hash(
                os.environ.get('ADMIN_PASSWORD', 'admin123')
            )
            db.session.add(User(username='admin', password=hashed, is_admin=True, is_approved=True))
            db.session.commit()
            print("Default admin created: username='admin' password=ADMIN_PASSWORD env var (default: admin123)")

    init_telegram_bot(db, app, Proxy)
    return app


if __name__ == "__main__":
    create_app()

    def start_bot():
        try:
            telegram_bot.start_bot()
        except Exception as e:
            print(f"Bot crashed: {e}")
            time.sleep(30)
            start_bot()

    threading.Thread(target=start_bot, daemon=True).start()

    def delayed_ping():
        time.sleep(60)
        self_ping()

    threading.Thread(target=delayed_ping, daemon=True).start()

    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)
