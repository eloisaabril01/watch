import requests
import asyncio
import aiohttp
import time
import random
from typing import List, Dict, Tuple
from datetime import datetime, timedelta
import threading
import logging

db = None
Proxy = None


def init_proxy_model(database):
    global db, Proxy

    db = database

    class ProxyModel(db.Model):
        __tablename__ = 'proxy'
        id = db.Column(db.Integer, primary_key=True)
        proxy_string = db.Column(db.String(200), nullable=False, unique=True)
        proxy_type = db.Column(db.String(10), nullable=False)
        ip = db.Column(db.String(45), nullable=False)
        port = db.Column(db.Integer, nullable=False)
        is_working = db.Column(db.Boolean, default=True)
        response_time = db.Column(db.Float, nullable=True)
        last_checked = db.Column(db.DateTime, default=datetime.utcnow)
        success_rate = db.Column(db.Float, default=100.0)
        total_checks = db.Column(db.Integer, default=0)
        failed_checks = db.Column(db.Integer, default=0)
        created_at = db.Column(db.DateTime, default=datetime.utcnow)

    Proxy = ProxyModel
    return ProxyModel


class ProxyManager:
    def __init__(self):
        self.user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0',
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Mobile/15E148 Safari/604.1',
            'Mozilla/5.0 (Android 14; Mobile; rv:109.0) Gecko/121.0 Firefox/121.0',
        ]

    def get_random_user_agent(self):
        return random.choice(self.user_agents)

    def parse_proxy_string(self, proxy_string: str) -> Tuple[str, str, int]:
        proxy_string = proxy_string.strip()
        if proxy_string.startswith('http://'):
            proxy_type = 'http'
            proxy_string = proxy_string[7:]
        elif proxy_string.startswith('socks4://'):
            proxy_type = 'socks4'
            proxy_string = proxy_string[9:]
        elif proxy_string.startswith('socks5://'):
            proxy_type = 'socks5'
            proxy_string = proxy_string[9:]
        else:
            proxy_type = 'http'

        if ':' in proxy_string:
            parts = proxy_string.split(':')
            ip = parts[0]
            port = int(parts[1])
        else:
            raise ValueError("Invalid proxy format: missing port")

        return proxy_type, ip, port

    async def check_proxy(self, proxy_string: str, timeout: int = 10) -> Dict:
        try:
            proxy_type, ip, port = self.parse_proxy_string(proxy_string)
            proxy_url = f"{proxy_type}://{ip}:{port}" if proxy_type != 'http' else f"http://{ip}:{port}"
            start_time = time.time()
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.get('http://httpbin.org/ip', proxy=proxy_url) as response:
                    if response.status == 200:
                        return {'working': True, 'response_time': time.time() - start_time, 'error': None}
                    return {'working': False, 'response_time': None, 'error': f"HTTP {response.status}"}
        except Exception as e:
            return {'working': False, 'response_time': None, 'error': str(e)}

    async def bulk_check_proxies(self, proxy_list: List[str], max_concurrent: int = 100) -> List[Dict]:
        semaphore = asyncio.Semaphore(max_concurrent)

        async def check_with_semaphore(proxy):
            async with semaphore:
                return await self.check_proxy(proxy)

        tasks = [check_with_semaphore(p) for p in proxy_list]
        return await asyncio.gather(*tasks, return_exceptions=True)

    def add_proxies_from_text(self, text_content: str) -> Dict:
        if Proxy is None:
            return {'error': 'Proxy model not initialized'}

        lines = text_content.strip().split('\n')
        added_count = 0
        failed_count = 0
        duplicate_count = 0

        for line in lines:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            try:
                proxy_type, ip, port = self.parse_proxy_string(line)
                existing = Proxy.query.filter_by(proxy_string=line).first()
                if existing:
                    duplicate_count += 1
                    continue
                new_proxy = Proxy(proxy_string=line, proxy_type=proxy_type, ip=ip, port=port)
                db.session.add(new_proxy)
                added_count += 1
            except Exception as e:
                failed_count += 1
                logging.error(f"Failed to parse proxy {line}: {e}")

        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logging.error(f"Failed to save proxies: {e}")
            return {'error': str(e)}

        return {
            'added': added_count,
            'failed': failed_count,
            'duplicates': duplicate_count,
            'total_processed': len([l for l in lines if l.strip() and not l.startswith('#')])
        }

    def get_working_proxies(self, limit: int = None) -> list:
        if Proxy is None:
            return []
        query = Proxy.query.filter_by(is_working=True).order_by(Proxy.response_time.asc())
        if limit:
            query = query.limit(limit)
        return query.all()

    def get_fast_proxies(self, limit: int = 100) -> list:
        if Proxy is None:
            return []

        ultra_fast = Proxy.query.filter(
            Proxy.is_working == True,
            Proxy.response_time < 1.5,
            Proxy.success_rate > 90.0
        ).order_by(Proxy.response_time.asc()).limit(limit).all()

        if len(ultra_fast) >= limit // 2:
            return ultra_fast

        fast = Proxy.query.filter(
            Proxy.is_working == True,
            Proxy.response_time < 2.5,
            Proxy.success_rate > 80.0
        ).order_by(Proxy.response_time.asc()).limit(limit).all()

        combined = ultra_fast + [p for p in fast if p not in ultra_fast]
        if len(combined) >= 10:
            return combined[:limit]

        moderate = Proxy.query.filter(
            Proxy.is_working == True,
            Proxy.response_time < 4.0,
            Proxy.success_rate > 70.0
        ).order_by(Proxy.response_time.asc()).limit(limit).all()

        all_proxies = combined + [p for p in moderate if p not in combined]
        return all_proxies[:limit]

    def get_proxy_for_session(self, session_id: int) -> Tuple[str, str]:
        fast = self.get_fast_proxies()
        if fast:
            return fast[session_id % len(fast)].proxy_string, self.get_random_user_agent()
        working = self.get_working_proxies()
        if working:
            return working[session_id % len(working)].proxy_string, self.get_random_user_agent()
        return None, self.get_random_user_agent()

    def get_proxies_for_frames(self, session_id: int, frame_count: int) -> List[Dict]:
        fast = self.get_fast_proxies(limit=500)
        if not fast:
            fast = self.get_working_proxies(limit=200)
        if not fast:
            return []

        http_p = [p for p in fast if p.proxy_type.lower() == 'http']
        socks4_p = [p for p in fast if p.proxy_type.lower() == 'socks4']
        socks5_p = [p for p in fast if p.proxy_type.lower() == 'socks5']

        frame_proxies = []
        for frame_index in range(frame_count):
            if frame_index % 3 == 0 and http_p:
                pool = http_p
            elif frame_index % 3 == 1 and socks5_p:
                pool = socks5_p
            elif frame_index % 3 == 2 and socks4_p:
                pool = socks4_p
            else:
                pool = fast

            idx = (session_id * 127 + frame_index * 73 + int(time.time()) % 97) % len(pool)
            selected = pool[idx]
            time_offset = int(time.time() * 1000) % 1000
            ua_seed = (session_id + frame_index + time_offset) % len(self.user_agents)

            frame_proxies.append({
                'proxy_string': selected.proxy_string,
                'proxy_type': selected.proxy_type,
                'user_agent': self.user_agents[ua_seed],
                'response_time': selected.response_time,
                'success_rate': selected.success_rate,
                'frame_id': f"f_{session_id}_{frame_index}_{time_offset}",
                'geographic_region': self.get_proxy_region(selected.ip),
                'is_premium': (selected.response_time or 99) < 1.0 and (selected.success_rate or 0) > 95.0
            })

        return frame_proxies

    def get_proxy_region(self, ip: str) -> str:
        try:
            first = int(ip.split('.')[0])
            if first < 128:
                return 'US/CA'
            elif first < 192:
                return 'EU'
            elif first < 224:
                return 'APAC'
            return 'OTHER'
        except Exception:
            return 'UNKNOWN'

    def abbreviate_proxy_string(self, proxy_string: str) -> str:
        try:
            proxy_type, ip, port = self.parse_proxy_string(proxy_string)
            parts = ip.split('.')
            last = parts[-1] if len(parts) == 4 else '?'
            return f"***{last}:{port} ({proxy_type.upper()})"
        except Exception:
            return "***:*** (UNK)"

    def get_abbreviated_proxy_info_for_session(self, session_id: int) -> Dict:
        fast = self.get_fast_proxies()
        pool = fast if fast else self.get_working_proxies()
        if not pool:
            return None
        p = pool[session_id % len(pool)]
        return {
            'abbreviated_string': self.abbreviate_proxy_string(p.proxy_string),
            'proxy_type': p.proxy_type.upper(),
            'response_time': p.response_time,
            'success_rate': p.success_rate,
            'is_fast': bool(fast)
        }

    def get_frame_proxy_details(self, session_id: int, frame_count: int) -> List[Dict]:
        fast = self.get_fast_proxies()
        pool = fast if fast else self.get_working_proxies()
        if not pool:
            return []

        details = []
        for i in range(frame_count):
            p = pool[(session_id * 100 + i) % len(pool)]
            details.append({
                'frame_index': i,
                'abbreviated_string': self.abbreviate_proxy_string(p.proxy_string),
                'proxy_type': p.proxy_type.upper(),
                'response_time': p.response_time,
                'success_rate': p.success_rate,
                'is_fast': (p.response_time or 99) < 3.0
            })
        return details

    def get_proxy_info_for_session(self, session_id: int) -> Dict:
        return self.get_abbreviated_proxy_info_for_session(session_id)

    async def update_proxy_status(self):
        if Proxy is None:
            return
        all_proxies = Proxy.query.all()
        if not all_proxies:
            return

        proxy_strings = [p.proxy_string for p in all_proxies]
        results = await self.bulk_check_proxies(proxy_strings)

        for proxy, result in zip(all_proxies, results):
            if isinstance(result, Exception):
                result = {'working': False, 'response_time': None, 'error': str(result)}

            proxy.total_checks += 1
            proxy.last_checked = datetime.utcnow()

            if result.get('working'):
                proxy.is_working = True
                proxy.response_time = result['response_time']
            else:
                proxy.failed_checks += 1
                proxy.is_working = False
                proxy.response_time = None

            proxy.success_rate = ((proxy.total_checks - proxy.failed_checks) / proxy.total_checks) * 100

            if proxy.total_checks >= 10 and proxy.success_rate < 10:
                db.session.delete(proxy)

        try:
            db.session.commit()
            logging.info(f"Updated status for {len(all_proxies)} proxies")
        except Exception as e:
            db.session.rollback()
            logging.error(f"Failed to update proxy status: {e}")


proxy_manager = ProxyManager()
