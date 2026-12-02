import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

APP_VERSION = "1.0.0"
GITHUB_REPO = "Lacas0010/conversor-python"
RELEASES_API_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_API_LIST = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=10"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"

_ALLOWED_DOWNLOAD_PREFIXES = (
    "https://github.com/",
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
)

_update_lock = threading.Lock()
_update_state = {
    "status": "idle",
    "message": "",
    "downloaded_bytes": 0,
    "total_bytes": 0,
    "percent": 0,
    "target_version": None,
}


def parse_version(tag: str) -> tuple:
    """Converte uma tag de versão (ex: 'v1.2.3-beta') em uma tupla comparável de inteiros."""
    if not tag:
        return (0,)
    clean = str(tag).strip().lstrip("vV")
    clean = re.split(r"[-+]", clean, maxsplit=1)[0]
    nums = [int(n) for n in re.findall(r"\d+", clean)]
    return tuple(nums) if nums else (0,)


def is_newer_version(remote_tag: str, current_version: str = APP_VERSION) -> bool:
    """Retorna True se remote_tag for estritamente maior que current_version."""
    remote = parse_version(remote_tag)
    current = parse_version(current_version)
    max_len = max(len(remote), len(current))
    remote_padded = remote + (0,) * (max_len - len(remote))
    current_padded = current + (0,) * (max_len - len(current))
    return remote_padded > current_padded


def _escolher_asset_executavel(assets: list):
    """Seleciona o asset .exe mais adequado de uma release do GitHub."""
    if not isinstance(assets, list):
        return None
    exe_assets = [
        asset for asset in assets
        if isinstance(asset, dict) and str(asset.get("name", "")).lower().endswith(".exe")
    ]
    if not exe_assets:
        return None
    for asset in exe_assets:
        if "conversor" in str(asset.get("name", "")).lower():
            return asset
    return exe_assets[0]


def _github_get_json(url: str, timeout: int = 10):
    """Realiza requisição GET autenticada por User-Agent padrão para a API do GitHub."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"Conversor-Universal/{APP_VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def verificar_atualizacao(timeout: int = 10) -> dict:
    """Consulta a aba Releases do GitHub e informa se há nova versão disponível."""
    is_frozen = getattr(sys, "frozen", False)
    base_response = {
        "current_version": APP_VERSION,
        "latest_version": APP_VERSION,
        "update_available": False,
        "release_name": "",
        "release_notes": "",
        "release_url": RELEASES_PAGE_URL,
        "published_at": "",
        "download_url": "",
        "asset_name": "",
        "asset_size": 0,
        "is_frozen": is_frozen,
        "can_auto_install": False,
    }

    release = None
    try:
        release = _github_get_json(RELEASES_API_LATEST, timeout=timeout)
    except urllib.error.HTTPError as http_err:
        if http_err.code == 404:
            try:
                releases = _github_get_json(RELEASES_API_LIST, timeout=timeout)
                if isinstance(releases, list):
                    valid = [r for r in releases if isinstance(r, dict) and not r.get("draft")]
                    if valid:
                        release = valid[0]
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
                return {
                    **base_response,
                    "status": "offline",
                    "message": f"Não foi possível consultar atualizações: {err}",
                }
        else:
            return {
                **base_response,
                "status": "error",
                "message": f"Erro HTTP {http_err.code} ao consultar o GitHub Releases.",
            }
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
        return {
            **base_response,
            "status": "offline",
            "message": f"Sem conexão com o GitHub (modo offline): {err}",
        }

    if not release or not isinstance(release, dict):
        return {
            **base_response,
            "status": "no_releases",
            "message": "Nenhuma release publicada encontrada no repositório.",
        }

    tag_name = str(release.get("tag_name") or "").strip()
    latest_version = tag_name.lstrip("vV") or APP_VERSION
    update_available = is_newer_version(tag_name, APP_VERSION)
    asset = _escolher_asset_executavel(release.get("assets", []))
    download_url = str(asset.get("browser_download_url", "")) if asset else ""

    return {
        **base_response,
        "status": "update_available" if update_available else "up_to_date",
        "latest_version": latest_version,
        "update_available": update_available,
        "release_name": str(release.get("name") or tag_name or f"v{latest_version}"),
        "release_notes": str(release.get("body") or "").strip(),
        "release_url": str(release.get("html_url") or RELEASES_PAGE_URL),
        "published_at": str(release.get("published_at") or ""),
        "download_url": download_url,
        "asset_name": str(asset.get("name", "")) if asset else "",
        "asset_size": int(asset.get("size", 0) or 0) if asset else 0,
        "can_auto_install": bool(is_frozen and download_url),
        "message": (
            f"Nova versão v{latest_version} disponível!"
            if update_available
            else f"Você já está na versão mais recente (v{APP_VERSION})."
        ),
    }


def _set_update_state(**kwargs) -> None:
    with _update_lock:
        _update_state.update(kwargs)


def obter_status_atualizacao() -> dict:
    """Retorna uma cópia thread-safe do estado atual do download/instalação."""
    with _update_lock:
        return dict(_update_state)


def _executar_download_e_substituicao(download_url: str, target_version: str) -> None:
    """Baixa o novo executável, valida o binário PE e agenda a substituição via script .bat."""
    target_exe = sys.executable
    target_dir = os.path.dirname(os.path.abspath(target_exe))
    tmp_path = os.path.join(target_dir, "Conversor_Universal_update.tmp")

    try:
        try:
            with open(tmp_path, "wb") as test_f:
                test_f.write(b"")
        except OSError:
            tmp_path = os.path.join(tempfile.gettempdir(), "Conversor_Universal_update.tmp")

        req = urllib.request.Request(
            download_url,
            headers={"User-Agent": f"Conversor-Universal/{APP_VERSION}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            total_bytes = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            chunk_size = 256 * 1024

            _set_update_state(
                status="downloading",
                message="Baixando atualização do GitHub...",
                downloaded_bytes=0,
                total_bytes=total_bytes,
                percent=0,
                target_version=target_version,
            )

            with open(tmp_path, "wb") as out_file:
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    out_file.write(chunk)
                    downloaded += len(chunk)
                    percent = int((downloaded / total_bytes) * 100) if total_bytes > 0 else 0
                    _set_update_state(
                        downloaded_bytes=downloaded,
                        total_bytes=total_bytes,
                        percent=min(percent, 99),
                    )

        file_size = os.path.getsize(tmp_path)
        with open(tmp_path, "rb") as check_file:
            header = check_file.read(2)

        if file_size <= 1024 or header != b"MZ":
            raise ValueError("Arquivo baixado inválido ou corrompido (assinatura PE ausente).")

        _set_update_state(
            status="installing",
            message="Preparando substituição e reinicialização...",
            percent=100,
        )

        pid = os.getpid()
        bat_path = os.path.join(tempfile.gettempdir(), f"conversor_update_{pid}.bat")
        bat_content = (
            "@echo off\n"
            "setlocal\n"
            f"set \"PID={pid}\"\n"
            f"set \"NEWEXE={tmp_path}\"\n"
            f"set \"TARGET={target_exe}\"\n"
            ":wait_proc\n"
            "tasklist /FI \"PID eq %PID%\" 2>NUL | find /I \"%PID%\" >NUL\n"
            "if not errorlevel 1 (\n"
            "    timeout /t 1 /nobreak >NUL\n"
            "    goto wait_proc\n"
            ")\n"
            "set /a tries=0\n"
            ":move_retry\n"
            "set /a tries+=1\n"
            "move /Y \"%NEWEXE%\" \"%TARGET%\" >NUL 2>&1\n"
            "if exist \"%NEWEXE%\" (\n"
            "    if %tries% LSS 30 (\n"
            "        timeout /t 1 /nobreak >NUL\n"
            "        goto move_retry\n"
            "    )\n"
            "    goto cleanup\n"
            ")\n"
            "start \"\" \"%TARGET%\"\n"
            ":cleanup\n"
            "del \"%~f0\" >NUL 2>&1\n"
        )
        with open(bat_path, "w", encoding="mbcs", errors="replace") as bat_file:
            bat_file.write(bat_content)

        creation_flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
        subprocess.Popen(
            ["cmd.exe", "/c", bat_path],
            creationflags=creation_flags,
            close_fds=True,
        )

        _set_update_state(
            status="restarting",
            message="Atualização pronta! Reiniciando o aplicativo...",
            percent=100,
        )
        time.sleep(1.5)
        os._exit(0)

    except Exception as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        _set_update_state(
            status="error",
            message=f"Falha ao atualizar: {exc}",
        )


def iniciar_atualizacao(download_url: str = None, target_version: str = None) -> dict:
    """Valida pré-requisitos e inicia o download/substituição em thread em segundo plano."""
    with _update_lock:
        if _update_state["status"] in ("downloading", "installing", "restarting"):
            return {
                "started": False,
                "message": "Já existe uma atualização em andamento.",
                "state": dict(_update_state),
            }

    if not getattr(sys, "frozen", False):
        return {
            "started": False,
            "message": "A substituição automática funciona apenas no executável compilado (.exe).",
            "state": obter_status_atualizacao(),
        }

    if not download_url:
        info = verificar_atualizacao()
        if not info.get("update_available"):
            return {
                "started": False,
                "message": info.get("message") or "Nenhuma atualização disponível.",
                "state": obter_status_atualizacao(),
            }
        download_url = info.get("download_url")
        target_version = target_version or info.get("latest_version")

    if not download_url:
        return {
            "started": False,
            "message": "Nenhum arquivo .exe anexado na release do GitHub.",
            "state": obter_status_atualizacao(),
        }

    if not any(download_url.startswith(prefix) for prefix in _ALLOWED_DOWNLOAD_PREFIXES):
        return {
            "started": False,
            "message": "URL de download não autorizada (fora dos domínios oficiais do GitHub).",
            "state": obter_status_atualizacao(),
        }

    _set_update_state(
        status="downloading",
        message="Iniciando download da atualização...",
        downloaded_bytes=0,
        total_bytes=0,
        percent=0,
        target_version=target_version,
    )

    thread = threading.Thread(
        target=_executar_download_e_substituicao,
        args=(download_url, target_version or ""),
        daemon=True,
    )
    thread.start()

    return {
        "started": True,
        "message": "Atualização iniciada em segundo plano.",
        "state": obter_status_atualizacao(),
    }
