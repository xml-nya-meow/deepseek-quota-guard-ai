"""Connect to a user's gateway and export the pinned, attributed upstream for self-hosting."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from http.client import HTTPException
from pathlib import Path, PurePosixPath
import shutil
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import ZipFile

from .core import DataStore


UPSTREAM_COMMIT = '0db3001be5869d09ead6c5c47684d7545fb32132'
ARCHIVE_HASH = '76335f67f3820f063297b6745aca2707f3f55ae9e75e049066dec1693479bdf4'
ASSETS = Path(__file__).resolve().parents[1] / 'third_party' / 'deepseek-gateway'
SETTINGS = '团队网关.json'
UPSTREAM_URL = 'https://github.com/TesterNaN/deepseek-gateway/tree/' + UPSTREAM_COMMIT
DEPLOY_FOLDER = 'deepseek-gateway-' + UPSTREAM_COMMIT[:7]


def web_address(value: str) -> str:
    message = '请输入完整的 http:// 或 https:// 地址，凭据、查询参数和片段请勿填入地址。'
    if not isinstance(value, str):
        raise ValueError(message)
    value = value.strip()
    if not value or any(c.isspace() or ord(c) < 32 or c == '\\' for c in value):
        raise ValueError(message)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError(message) from None
    if (parts.scheme not in {'https', 'http'} or not host or parts.username is not None
            or parts.password is not None or port == 0 or '?' in value or '#' in value):
        raise ValueError(message)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/'), '', ''))


@dataclass(frozen=True)
class GatewayConfig:
    proxy: str = 'http://127.0.0.1:5000'
    admin: str = 'http://127.0.0.1:8000/admin'

    def __post_init__(self):
        object.__setattr__(self, 'proxy', web_address(self.proxy))
        object.__setattr__(self, 'admin', web_address(self.admin))

    def save(self, home: Path):
        home.mkdir(parents=True, exist_ok=True)
        DataStore._write_json(home / SETTINGS, {'schema': 1, 'proxy': self.proxy, 'admin': self.admin})

    @classmethod
    def load(cls, home: Path):
        try:
            data = json.loads((home / SETTINGS).read_text(encoding='utf-8'))
        except FileNotFoundError:
            return cls()
        if not isinstance(data, dict) or type(data.get('schema')) != int or data['schema'] != 1:
            raise ValueError('无法识别已保存的网关配置。')
        return cls(data.get('proxy'), data.get('admin'))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def check_health(proxy: str) -> tuple[bool, str]:
    url = web_address(proxy) + '/health'
    request = Request(url, headers={'Accept': 'application/json'})
    try:
        # Do not follow a health probe to a login page or another service.
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=4) as response:
            if response.status != 200:
                return False, f'健康检查返回 HTTP {response.status}。'
            body = response.read(4097)
        if len(body) <= 4096:
            data = json.loads(body)
            if isinstance(data, dict) and data.get('status') == 'ok':
                return True, '业务端口在线 · /health 返回正常。'
    except HTTPError as exc:
        exc.close()
        return False, f'健康检查返回 HTTP {exc.code}，请核对业务地址与访问策略。'
    except (URLError, OSError, HTTPException):
        return False, '业务端口未连接。请检查网关是否已启动、端口和 TLS 证书是否正确。'
    except (ValueError, UnicodeError, RecursionError):
        pass
    return False, '服务已响应，但未返回此网关的健康状态。请核对业务地址。'


def _local_source(relative: str, content: bytes) -> bytes:
    # Keep the bundled MIT archive untouched. Only the exported working copy is amended.
    if relative == 'app/api/auth.py':
        for template in ('login.html', 'admin.html'):
            before = f'templates.TemplateResponse("{template}", '.encode()
            if content.count(before) != 1:
                raise ValueError('网关模板版本与部署脚本不符。')
            content = content.replace(before, f'templates.TemplateResponse(request, "{template}", '.encode())
    elif relative in ('app/templates/login.html', 'app/templates/admin.html'):
        content = b''.join(line for line in content.splitlines(keepends=True)
                           if b'https://fonts.googleapis.com/' not in line)
    elif relative == 'app/main.py':
        content = content.replace(b'logging.basicConfig(level=logging.INFO)',
                                  b'logging.basicConfig(level=logging.WARNING)')
    elif relative == 'app/billing.py':
        content = content.replace(b'{virtual_key}', b'[redacted]')
    return content


def export_deployment(parent: Path) -> Path:
    """Generate a new local edition; never merge with an existing database or setup."""
    parent = Path(parent).resolve(strict=True)
    dest = parent / DEPLOY_FOLDER
    if dest.exists():
        raise FileExistsError('该目录已有同名网关。可继续使用已导出的套件，或选择其他目录。')
    archive = ASSETS / 'upstream.zip'
    if sha256(archive.read_bytes()).hexdigest() != ARCHIVE_HASH:
        raise ValueError('随包网关源码校验失败。请从完整安装包恢复。')
    prefix = 'deepseek-gateway-' + UPSTREAM_COMMIT
    with TemporaryDirectory(prefix='.gateway-export-', dir=parent) as temporary:
        stage = Path(temporary) / DEPLOY_FOLDER
        stage.mkdir()
        with ZipFile(archive) as source:
            for member in source.infolist():
                if member.is_dir():
                    continue
                relative = PurePosixPath(member.filename).relative_to(prefix)
                if '..' in relative.parts or relative.as_posix() == 'test_full.py':
                    continue
                path = stage / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_local_source(relative.as_posix(), source.read(member)))
        settings = {'proxy_host': '127.0.0.1', 'proxy_port': 5000, 'admin_host': '127.0.0.1',
                    'admin_port': 8000, 'background': {'enabled': False, 'url': ''}}
        (stage / 'config.json').write_text(json.dumps(settings, indent=2), encoding='utf-8')
        for name in ('requirements-local.txt', '启动本机网关.cmd'):
            shutil.copyfile(ASSETS / name, stage / name)
        (stage / '本机使用说明.txt').write_text(
            '本机团队网关  ·  TesterNaN/deepseek-gateway\n'
            '来源 ' + UPSTREAM_URL + '\n\n'
            '1. 先安装带 Windows py 启动器的 Python 3.12。\n'
            '2. 双击“启动本机网关.cmd”。首次需要联网从 PyPI 安装本目录内的独立依赖。\n'
            '3. 保留控制台窗口。在额度管理器的“团队网关”中检查连接、打开管理面板。\n'
            '4. 以 admin 和控制台显示的临时密码登录，再在管理面板配置上游 Key、生成虚拟 Key。\n'
            '5. 客户端填写业务地址 http://127.0.0.1:5000，用虚拟 Key 调用。关闭控制台会停止本机网关。\n\n'
            '本机导出版本使用回环端口、关闭远程壁纸和字体并适配固定版本的模板接口。'
            '业务端口和管理端口在 config.json 配置。虚拟 Key、余额、上游配置保存于 keys.db。'
            '备份时把该数据库作为敏感文件保管；更新程序时保留原目录。\n'
            '额度管理器只保存地址并发送健康检查。此服务独立计费，余额与 DeepSeek 平台账单需分别核对。\n',
            encoding='utf-8-sig')
        stage.rename(dest)
    return dest
