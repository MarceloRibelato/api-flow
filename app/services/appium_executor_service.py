import logging
import json
import html
import time
import os
import re
import subprocess
import uuid
import base64

logger = logging.getLogger(__name__)

_ANDROID_DEVICE_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")
_ANDROID_PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*$")


def _build_adb_base_cmd(device_name_or_arg: str = None) -> list:
    """Builds a safe argument list for `adb` (never via shell=True)."""
    if not device_name_or_arg:
        return ["adb"]
    raw = str(device_name_or_arg).strip()
    if raw.startswith("-s "):
        raw = raw[3:].strip()
    if not raw or raw == "Android Emulator":
        return ["adb"]
    if not _ANDROID_DEVICE_RE.fullmatch(raw):
        raise ValueError(f"Invalid Android device serial: {raw!r}")
    return ["adb", "-s", raw]


def _validate_android_package(pkg: str) -> str:
    """Validates an Android package identifier against strict allowlist characters."""
    cleaned = str(pkg or "").strip()
    if not cleaned or not _ANDROID_PKG_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Android package identifier: {pkg!r}")
    return cleaned


_UNSET = object()


class AppiumExecutorService:
    """
    Executes mobile steps via Appium (Local/BrowserStack/SauceLabs)
    or Playwright ADB (experimental).

    Settings are loaded from the `product_mobile_settings` table,
    accessed by passing a `db` session and `product_id` into `start()`.
    """

    def __init__(self):
        self._driver = None
        self._captured_requests = []
        self._provider = None
        self._settings = {}
        self._video_dir = None
        self._is_recording = False
        self._is_first_step = True
        self._acquired_device_info = None
        self._variables = {}
        self._db = None
        self._product_id = None
        self._env_id = None

    def set_variable_context(self, variables: dict = None, db=None, product_id: int = None, env_id=_UNSET):
        if variables is not None:
            self._variables = {
                (str(k).strip().upper() if isinstance(k, str) else k): v
                for k, v in variables.items()
            }
        if db is not None:
            self._db = db
        if product_id is not None:
            self._product_id = product_id
        if env_id is not _UNSET:
            self._env_id = env_id

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, video_dir: str = None, db=None, product_id: int = None, device_id: int = None, allowed_device_ids: list = None):
        import asyncio
        return await asyncio.to_thread(self.start_sync, video_dir, db, product_id, device_id, allowed_device_ids)

    async def execute_step(self, step_data: dict, capture_screenshot: bool = False, db=None, user_id=None) -> dict:
        import asyncio
        return await asyncio.to_thread(self.execute_step_sync, step_data, capture_screenshot, db, user_id)

    async def close(self):
        import asyncio
        return await asyncio.to_thread(self.close_sync)

    async def stop(self, trace_path=None):
        return await self.close()

    async def stop_screen_recording(self):
        import asyncio
        return await asyncio.to_thread(self._stop_screen_recording)

    async def start_screen_recording(self, video_dir: str = None):
        import asyncio
        if video_dir:
            self._video_dir = video_dir
        return await asyncio.to_thread(self._start_screen_recording)

    async def restart(self, package_name: str = None):
        import asyncio
        return await asyncio.to_thread(self.restart_app, package_name)

    def _get_package_name(self) -> str | None:
        app_id = self._settings.get("app_identifier", "")
        if app_id:
            if "/" in app_id:
                return app_id.split("/", 1)[0]
            if not app_id.lower().endswith(".apk") and "\\" not in app_id:
                return app_id
        if self._driver:
            try:
                pkg = self._driver.capabilities.get("appPackage") or getattr(self._driver, "current_package", None)
                if pkg:
                    return pkg
            except Exception:
                pass
        return None

    def restart_app(self, package_name: str = None):
        """Reinicia o aplicativo para a tela inicial utilizando terminate_app e activate_app."""
        if not self._driver:
            return
        pkg = package_name or self._get_package_name()
        if not pkg:
            logger.debug("📱 [Appium] No package name available to restart app.")
            return

        try:
            try:
                self._driver.hide_keyboard()
            except Exception:
                pass
            logger.info(f"📱 [Appium] Restarting app '{pkg}' to ensure clean initial state...")
            try:
                self._driver.terminate_app(pkg)
            except Exception as te:
                logger.debug(f"terminate_app: {te}")
            time.sleep(1)
            try:
                self._driver.activate_app(pkg)
            except Exception as ae:
                logger.debug(f"activate_app: {ae}")
            self._is_first_step = True
            time.sleep(2)
            logger.info(f"📱 [Appium] App '{pkg}' restarted successfully.")
        except Exception as err:
            logger.warning(f"⚠️ [Appium] Could not restart app '{pkg}': {err}")

    def start_sync(self, video_dir: str = None, db=None, product_id: int = None, device_id: int = None, allowed_device_ids: list = None):
        """Inicializa o driver mobile com as configurações do produto e pool de dispositivos."""
        try:
            self._is_first_step = True
            # Load settings from DB if available
            if db and product_id:
                from app.services.product_service import ProductService
                from app.services.mobile_device_pool_service import MobileDevicePoolService

                settings_obj = ProductService.get_mobile_settings(db, product_id)
                self._settings = {
                    "provider": settings_obj.provider or "appium_local",
                    "server_url": settings_obj.server_url or "http://localhost:4723",
                    "auth_user": settings_obj.auth_user or "",
                    "auth_token": settings_obj.auth_token or "",
                    "device_name": settings_obj.device_name or "Android Emulator",
                    "platform_version": settings_obj.platform_version or "",
                    "app_identifier": settings_obj.app_identifier or "",
                    "custom_capabilities": getattr(settings_obj, "custom_capabilities", None) or "",
                }

                # Acquire device from pool and reserve dedicated ports
                try:
                    self._acquired_device_info = MobileDevicePoolService.acquire_device(
                        db=db,
                        product_id=product_id,
                        device_id=device_id,
                        allowed_device_ids=allowed_device_ids
                    )
                    pool_dev = self._acquired_device_info.get("device")
                    if pool_dev:
                        if pool_dev.device_name:
                            self._settings["device_name"] = pool_dev.device_name
                        if pool_dev.platform_version:
                            self._settings["platform_version"] = pool_dev.platform_version
                        if pool_dev.provider_override:
                            self._settings["provider"] = pool_dev.provider_override
                        if pool_dev.server_url:
                            self._settings["server_url"] = pool_dev.server_url
                        if pool_dev.auth_user:
                            self._settings["auth_user"] = pool_dev.auth_user
                        if pool_dev.auth_token:
                            self._settings["auth_token"] = pool_dev.auth_token
                        if pool_dev.app_identifier:
                            self._settings["app_identifier"] = pool_dev.app_identifier
                        if pool_dev.custom_capabilities:
                            self._settings["custom_capabilities"] = pool_dev.custom_capabilities
                    elif self._acquired_device_info.get("device_name"):
                        self._settings["device_name"] = self._acquired_device_info["device_name"]
                except Exception as pool_err:
                    logger.warning(f"⚠️ [Device Pool] acquire_device notice: {pool_err}")

                self._provider = self._settings["provider"]
                logger.info(f"📱 [Appium] Loaded settings for product {product_id}: "
                            f"provider={self._provider}, device={self._settings['device_name']}")
            else:
                # Fallback defaults
                self._provider = "appium_local"
                self._settings = {
                    "server_url": "http://localhost:4723",
                    "device_name": "Android Emulator",
                    "platform_version": "",
                    "app_identifier": "",
                    "custom_capabilities": "",
                }
                logger.warning("📱 [Appium] No DB/product_id passed — using fallback defaults.")

            self._video_dir = video_dir

            # BrowserStack or SauceLabs: attach credentials to URL
            if self._provider in ("browserstack", "saucelabs"):
                self._start_cloud_driver()
            elif self._provider == "playwright_adb":
                self._start_playwright_adb()
            else:
                self._start_appium_local()

            if self._video_dir:
                self._start_screen_recording()

        except Exception as e:
            logger.error(f"📱 [Appium] Failed to start executor: {e}")
            raise

    def _apply_custom_capabilities(self, options):
        """Mescla capabilities customizadas definidas pelo usuário na sessão Appium."""
        custom_caps = self._settings.get("custom_capabilities")
        if not custom_caps:
            return
        
        parsed = None
        if isinstance(custom_caps, dict):
            parsed = custom_caps
        elif isinstance(custom_caps, str):
            custom_caps = custom_caps.strip()
            if custom_caps:
                try:
                    parsed = json.loads(custom_caps)
                except Exception as e:
                    logger.warning(f"⚠️ [Appium] Failed to parse custom_capabilities JSON string: {e}")
        
        if isinstance(parsed, dict):
            for cap_key, cap_val in parsed.items():
                try:
                    options.set_capability(cap_key, cap_val)
                    logger.info(f"📱 [Appium] Applied custom capability '{cap_key}': {cap_val}")
                except Exception as cap_err:
                    logger.warning(f"⚠️ [Appium] Failed to set custom capability '{cap_key}': {cap_err}")

    @staticmethod
    def _format_appium_connection_error(server_url: str, err: Exception) -> str | None:
        """Return a user-friendly message when the Appium server is unreachable or not started."""
        err_text = f"{type(err).__name__}: {err}"
        markers = (
            "Connection refused",
            "Max retries exceeded",
            "NewConnectionError",
            "Failed to establish a new connection",
            "NameResolutionError",
            "RemoteDisconnected",
            "ConnectTimeoutError",
        )
        if any(m in err_text for m in markers):
            return (
                f"Não foi possível conectar ao servidor Appium ({server_url}). "
                f"O Appium falhou ou não foi iniciado. Verifique se o serviço está rodando na porta configurada."
            )
        return None

    def _start_appium_local(self):
        """Conecta ao servidor Appium local via webdriver.Remote."""
        try:
            from appium import webdriver as appium_webdriver
            from appium.options.common.base import AppiumOptions

            options = AppiumOptions()
            configured_platform = str(self._settings.get("platform_name", "")).lower()
            custom_caps_str = str(self._settings.get("custom_capabilities", "")).lower()
            is_ios = "ios" in configured_platform or "xcuitest" in custom_caps_str or "bundleid" in custom_caps_str

            if is_ios:
                options.platform_name = "iOS"
                options.set_capability("appium:automationName", "XCUITest")
            else:
                options.platform_name = "Android"
                options.set_capability("appium:automationName", "UiAutomator2")

            dev_name_cap = self._settings["device_name"]
            options.set_capability("appium:deviceName", dev_name_cap)
            if dev_name_cap and dev_name_cap not in ("Android Emulator", "iPhone Simulator", "Android", "iOS"):
                options.set_capability("appium:udid", dev_name_cap)
            if self._settings.get("platform_version"):
                options.set_capability("appium:platformVersion", self._settings["platform_version"])
            if self._settings.get("app_identifier"):
                app_id = self._settings["app_identifier"]
                # Detect if it's an app file path (.apk/.ipa/.app) or an installed package/bundleId
                is_app_file = (
                    app_id.lower().endswith(('.apk', '.ipa', '.app')) or
                    '\\' in app_id or
                    ('/' in app_id and not app_id.startswith('com.') and not app_id.startswith('br.') and not app_id.startswith('io.'))
                )
                if is_app_file:
                    if app_id.startswith('C:\\') or app_id.startswith('c:\\'):
                        logger.warning(f"📱 [Appium] App path '{app_id}' is a Windows local path. "
                                       "Ensure Appium server runs on the host (not inside Docker).")
                    options.set_capability("appium:app", app_id)
                    logger.info(f"📱 [Appium] Using app install path: {app_id}")
                else:
                    if is_ios:
                        options.set_capability("appium:bundleId", app_id)
                        logger.info(f"📱 [Appium] Using iOS bundleId: {app_id}")
                    else:
                        if '/' in app_id:
                            pkg, activity = app_id.split('/', 1)
                            options.set_capability("appium:appPackage", pkg)
                            options.set_capability("appium:appActivity", activity)
                            options.set_capability("appium:appWaitActivity", "*")
                            logger.info(f"📱 [Appium] Using package: {pkg} and activity: {activity}")
                        else:
                            options.set_capability("appium:appPackage", app_id)
                            options.set_capability("appium:appWaitActivity", "*")
                            dev_name = self._settings.get("device_name")
                            dev_arg = f"-s {dev_name}" if dev_name and dev_name != "Android Emulator" else ""
                            resolved_act = self._resolve_android_launch_activity(app_id, dev_arg)
                            if resolved_act:
                                options.set_capability("appium:appActivity", resolved_act)
                                logger.info(f"📱 [Appium] Auto-resolved launchable activity: {resolved_act}")
            # Ensure physical/emulator device screen is awake, unlocked, and stays on
            if not is_ios:
                try:
                    dev_name = self._settings.get("device_name")
                    adb_cmd = _build_adb_base_cmd(dev_name)
                    for adb_args in (
                        ["shell", "svc", "power", "stayon", "true"],
                        ["shell", "input", "keyevent", "224"],
                        ["shell", "wm", "dismiss-keyguard"],
                    ):
                        subprocess.run(
                            [*adb_cmd, *adb_args],
                            shell=False,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5,
                        )
                    logger.info(f"📱 [Appium] Sent ADB wake, dismiss-keyguard and stayon commands to device ({dev_name or 'default'})")
                except Exception as adb_err:
                    logger.debug(f"Device wake via ADB notice: {adb_err}")

            options.set_capability("appium:noReset", True)
            options.set_capability("appium:autoGrantPermissions", True)
            options.set_capability("appium:newCommandTimeout", 3600)
            options.set_capability("appium:ignoreUnimportantViews", True)
            options.set_capability("appium:disableWindowAnimation", True)
            options.set_capability("appium:unicodeKeyboard", True)
            options.set_capability("appium:resetKeyboard", True)
            options.set_capability("appium:waitForIdleTimeout", 0)

            # Apply dynamic ports from Device Pool if allocated
            if getattr(self, '_acquired_device_info', None) and not is_ios:
                sys_port = self._acquired_device_info.get("system_port")
                if sys_port:
                    options.set_capability("appium:systemPort", sys_port)
                    logger.info(f"🔌 [Appium] Injected dynamic systemPort={sys_port}")
                mjpeg_port = self._acquired_device_info.get("mjpeg_port")
                if mjpeg_port:
                    options.set_capability("appium:mjpegServerPort", mjpeg_port)
                    logger.info(f"🔌 [Appium] Injected dynamic mjpegServerPort={mjpeg_port}")

            # Apply custom capabilities (overrides default options if specified)
            self._apply_custom_capabilities(options)

            server_url = self._settings["server_url"]
            
            # Automatically route localhost to host machine when running in Docker
            if "localhost" in server_url or "127.0.0.1" in server_url:
                server_url = server_url.replace("localhost", "host.docker.internal").replace("127.0.0.1", "host.docker.internal")
                logger.info("📱 [Appium] Auto-rewriting localhost to host.docker.internal for Docker networking")

            try:
                self._driver = appium_webdriver.Remote(
                    command_executor=server_url,
                    options=options
                )
            except Exception as remote_err:
                err_str = str(remote_err)
                if not is_ios and ("Unable to resolve the launchable activity" in err_str or "No activity found" in err_str):
                    logger.warning(f"📱 [Appium] Activity resolution failed for '{app_id}'. Trying '.MainActivity' fallback...")
                    try:
                        options.set_capability("appium:appActivity", ".MainActivity")
                        options.set_capability("appium:appWaitActivity", "*")
                        self._driver = appium_webdriver.Remote(
                            command_executor=server_url,
                            options=options
                        )
                    except Exception as main_act_err:
                        logger.warning(f"📱 [Appium] '.MainActivity' fallback failed ({main_act_err}). Trying autoLaunch=False attach fallback...")
                        # Remove appPackage/appActivity so Appium attaches to the current device screen
                        for cap_key in ("appium:appPackage", "appium:appActivity", "appium:appWaitActivity", "appPackage", "appActivity", "appWaitActivity"):
                            options._caps.pop(cap_key, None)
                        options.set_capability("appium:autoLaunch", False)
                        self._driver = appium_webdriver.Remote(
                            command_executor=server_url,
                            options=options
                        )
                        if app_id:
                            activated = False
                            try:
                                self._driver.activate_app(app_id)
                                activated = True
                            except Exception as act_err:
                                logger.warning(f"📱 [Appium] activate_app('{app_id}') failed after attach: {act_err}")
                            if not activated:
                                try:
                                    current_pkg = getattr(self._driver, "current_package", None) or ""
                                except Exception:
                                    current_pkg = ""
                                pkg_base = app_id.split("/")[0]
                                if current_pkg and (current_pkg == pkg_base or current_pkg.startswith(pkg_base) or pkg_base in current_pkg):
                                    logger.info(f"📱 [Appium] App flavor already in foreground: {current_pkg}. Continuing session.")
                                else:
                                    raise RuntimeError(
                                        f"Não foi possível abrir o app '{app_id}' no dispositivo "
                                        f"'{self._settings.get('device_name', 'Android')}' (pacote não instalado ou sem Activity lançável; "
                                        f"tela atual: '{current_pkg or 'desconhecida'}'). "
                                        f"Verifique o App ID nas Configurações Mobile (ex: sufixo .dev/.hml ou 'pacote/activity')."
                                    )
                else:
                    friendly_conn_err = self._format_appium_connection_error(server_url, remote_err)
                    if friendly_conn_err:
                        logger.error(f"📱 [Appium] {friendly_conn_err} (raw: {remote_err})")
                        raise RuntimeError(friendly_conn_err) from remote_err
                    raise
            self._driver.implicitly_wait(0)
            try:
                self._driver.update_settings({"waitForIdleTimeout": 0})
            except Exception:
                pass
            if not is_ios and self._settings.get("app_identifier"):
                _app_id = self._settings["app_identifier"]
                _is_file = (
                    _app_id.lower().endswith(('.apk', '.aab', '.ipa', '.app')) or
                    '\\' in _app_id or
                    ('/' in _app_id and not _app_id.startswith(('com.', 'br.', 'io.')))
                )
                if not _is_file:
                    _pkg_base = _app_id.split("/", 1)[0].strip()
                    try:
                        _cur_pkg = getattr(self._driver, "current_package", None) or ""
                    except Exception:
                        _cur_pkg = ""
                    if _pkg_base and _cur_pkg and _cur_pkg != _pkg_base and _pkg_base not in _cur_pkg:
                        logger.warning(f"📱 [Appium] App '{_pkg_base}' not in foreground after session start (current: '{_cur_pkg}'). Calling activate_app...")
                        try:
                            self._driver.activate_app(_pkg_base)
                        except Exception as _act_err:
                            logger.warning(f"📱 [Appium] activate_app('{_pkg_base}') warning: {_act_err}")
            logger.info(f"📱 [Appium] Connected to local server at {server_url}")

        except ImportError:
            logger.error("📱 [Appium] appium-python-client not installed. "
                         "Add 'Appium-Python-Client' to requirements.txt")
            raise RuntimeError("Appium-Python-Client not installed")
        except Exception as e:
            logger.error(f"📱 [Appium] Local connection failed: {e}")
            raise

    def _start_cloud_driver(self):
        """Conecta ao BrowserStack / SauceLabs via Remote WebDriver."""
        try:
            from appium import webdriver as appium_webdriver
            from appium.options.common.base import AppiumOptions

            options = AppiumOptions()
            configured_platform = str(self._settings.get("platform_name", "")).lower()
            custom_caps_str = str(self._settings.get("custom_capabilities", "")).lower()
            is_ios = "ios" in configured_platform or "xcuitest" in custom_caps_str or "bundleid" in custom_caps_str

            if is_ios:
                options.platform_name = "iOS"
                options.set_capability("appium:automationName", "XCUITest")
            else:
                options.platform_name = "Android"
                options.set_capability("appium:automationName", "UiAutomator2")

            s = self._settings

            options.set_capability("appium:deviceName", s["device_name"])
            if s.get("platform_version"):
                options.set_capability("appium:platformVersion", s["platform_version"])
            if s.get("app_identifier"):
                app_id = s["app_identifier"]
                is_app_file = (
                    app_id.lower().endswith(('.apk', '.ipa', '.app')) or
                    '\\' in app_id or
                    ('/' in app_id and not app_id.startswith('com.') and not app_id.startswith('br.') and not app_id.startswith('io.'))
                )
                if is_app_file:
                    options.set_capability("appium:app", app_id)
                else:
                    if is_ios:
                        options.set_capability("appium:bundleId", app_id)
                    else:
                        if '/' in app_id:
                            pkg, activity = app_id.split('/', 1)
                            options.set_capability("appium:appPackage", pkg)
                            options.set_capability("appium:appActivity", activity)
                            options.set_capability("appium:appWaitActivity", "*")
                        else:
                            options.set_capability("appium:appPackage", app_id)
            options.set_capability("appium:noReset", True)
            options.set_capability("appium:autoGrantPermissions", True)
            options.set_capability("appium:newCommandTimeout", 3600)
            options.set_capability("appium:ignoreUnimportantViews", True)
            options.set_capability("appium:disableWindowAnimation", True)
            options.set_capability("appium:unicodeKeyboard", True)
            options.set_capability("appium:resetKeyboard", True)
            options.set_capability("appium:waitForIdleTimeout", 0)

            # Apply custom capabilities (overrides default options if specified)
            self._apply_custom_capabilities(options)

            # Cloud-specific extras
            if self._provider == "browserstack":
                options.set_capability("bstack:options", {
                    "userName": s["auth_user"],
                    "accessKey": s["auth_token"],
                    "appiumVersion": "2.0.0",
                    "debug": False,
                    "networkLogs": True,
                })
                hub_url = (s.get("server_url") or "https://hub-cloud.browserstack.com/wd/hub")
            else:  # saucelabs
                options.set_capability("sauce:options", {
                    "username": s["auth_user"],
                    "accessKey": s["auth_token"],
                })
                hub_url = (s.get("server_url") or
                           f"https://{s['auth_user']}:{s['auth_token']}@ondemand.us-west-1.saucelabs.com/wd/hub")

            self._driver = appium_webdriver.Remote(
                command_executor=hub_url,
                options=options
            )
            self._driver.implicitly_wait(0)
            try:
                self._driver.update_settings({"waitForIdleTimeout": 0})
            except Exception:
                pass
            logger.info(f"📱 [Appium] Connected to cloud provider '{self._provider}' Cloud session started — device: {s['device_name']}")

        except ImportError:
            raise RuntimeError("Appium-Python-Client not installed")
        except Exception as e:
            logger.error(f"📱 [{self._provider}] Cloud connection failed: {e}")
            raise

    def _start_playwright_adb(self):
        """Experimental: Playwright + ADB Android control."""
        logger.info("🎭 [Playwright ADB] Starting experimental Android session.")
        # Currently a stub — Playwright doesn't natively support native Android apps.
        # Real implementation would require a custom bridge (e.g., py-android-viewclient + Playwright hybrid).
        self._driver = None
        logger.warning("🎭 [Playwright ADB] Not fully implemented yet. Steps will be simulated.")

    # ------------------------------------------------------------------
    # Step Execution
    # ------------------------------------------------------------------

    def pop_captured_requests(self):
        ret = self._captured_requests
        self._captured_requests = []
        return ret

    def _get_platform_selector(self, props: dict, allow_value_fallback: bool = False) -> str:
        logger.info(f"🔍 [Appium] _get_platform_selector props: {props}")
        if not self._driver:
            return props.get('selector') or (props.get('value', '') if allow_value_fallback else '')
        
        platform = str(self._driver.capabilities.get('platformName', 'android')).lower()
        logger.info(f"🔍 [Appium] detected platformName: {platform}")
        
        if platform == 'ios':
            selected = props.get('ios_selector') or props.get('selector') or (props.get('value', '') if allow_value_fallback else '')
            logger.info(f"🔍 [Appium] selected iOS selector: {selected}")
            return selected
        else:
            selected = props.get('android_selector') or props.get('selector') or (props.get('value', '') if allow_value_fallback else '')
            logger.info(f"🔍 [Appium] selected Android selector: {selected}")
            return selected

    def _save_screenshot(self, b64_data: str, prefix: str = "mobile") -> str:
        if not b64_data:
            return None
        import os
        import uuid
        import base64
        from app.main import VIDEO_DIR
        SCREENSHOT_DIR = os.path.join(os.path.dirname(VIDEO_DIR), "screenshots")
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        filename = f"{prefix}_{uuid.uuid4().hex[:8]}.png"
        path = os.path.join(SCREENSHOT_DIR, filename)
        try:
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64_data))
            return f"/screenshots/{filename}"
        except Exception as e:
            logger.error(f"Failed to save Appium screenshot: {e}")
            return None

    def _clear_element_text(self, el):
        """Robustly erases text from a mobile input element."""
        if not el:
            return
        logger.info("🧹 [Appium] Clearing input element text...")
        try:
            el.clear()
            time.sleep(0.15)
        except Exception as e:
            logger.warning(f"⚠️ [Appium] el.clear() failed: {e}")

        # Verify if text was erased; if text remains, execute backspace keycode loop
        try:
            current_text = (el.text or el.get_attribute('text') or el.get_attribute('value') or '').strip()
            hint_text = (el.get_attribute('hint') or '').strip()
            if current_text and current_text != hint_text:
                logger.info(f"🧹 [Appium] Text '{current_text}' remains after clear(). Executing backspace keycode loop...")
                try:
                    el.click()
                    time.sleep(0.1)
                except Exception:
                    pass

                text_len = len(current_text)
                for _ in range(text_len + 5):
                    try:
                        self._driver.press_keycode(67)  # KEYCODE_DEL
                        time.sleep(0.02)
                    except Exception:
                        break
        except Exception as err:
            logger.warning(f"⚠️ [Appium] Backspace keycode clear fallback error: {err}")

    def _resolve_android_launch_activity(self, pkg: str, dev_arg: str = "") -> str:
        """
        Pre-validates via ADB whether `pkg` is installed on the target Android device
        and resolves its MAIN/LAUNCHER activity via `resolve-activity` / `dumpsys package`
        to avoid opaque Appium 'No activity found' errors.
        """
        try:
            pkg = _validate_android_package(pkg)
            adb_cmd = _build_adb_base_cmd(dev_arg)
            pm_path = subprocess.run(
                [*adb_cmd, "shell", "pm", "path", pkg],
                shell=False, capture_output=True, text=True, timeout=5
            )
            if pm_path.returncode == 0 and not pm_path.stdout.strip():
                # Package is NOT installed on the connected device; look for similar packages
                hint = ""
                try:
                    last_part = pkg.split(".")[-1].lower()
                    brand_part = pkg.split(".")[2].lower() if len(pkg.split(".")) > 2 else ""
                    pkgs_out = subprocess.run(
                        [*adb_cmd, "shell", "pm", "list", "packages"],
                        shell=False, capture_output=True, text=True, timeout=5
                    )
                    if pkgs_out.returncode == 0:
                        candidates = [
                            line.replace("package:", "").strip()
                            for line in pkgs_out.stdout.splitlines()
                            if (last_part and last_part in line.lower()) or (brand_part and brand_part in line.lower())
                        ]
                        if candidates:
                            hint = f" Pacotes similares encontrados no dispositivo: {', '.join(candidates[:5])}."
                except Exception:
                    pass
                raise Exception(
                    f"O pacote '{pkg}' não está instalado no dispositivo conectado.{hint} "
                    "Verifique o App ID nas Configurações Mobile ou informe no formato 'pacote/activity'."
                )

            # Try standard resolve-activity first
            res = subprocess.run(
                [*adb_cmd, "shell", "cmd", "package", "resolve-activity", "--brief", pkg],
                shell=False, capture_output=True, text=True, timeout=5
            )
            if res.returncode == 0:
                lines = [l.strip() for l in res.stdout.splitlines() if l.strip() and "/" in l]
                if lines:
                    return lines[-1].split("/", 1)[1]

            # Fallback: inspect dumpsys package for MAIN/LAUNCHER activity or MainActivity
            dump = subprocess.run(
                [*adb_cmd, "shell", "dumpsys", "package", pkg],
                shell=False, capture_output=True, text=True, timeout=6
            )
            if dump.returncode == 0 and dump.stdout:
                m = re.search(rf"{re.escape(pkg)}/([A-Za-z0-9_.$]+)", dump.stdout)
                if m:
                    return m.group(1)
        except Exception as e:
            if "não está instalado no dispositivo" in str(e):
                raise
            logger.debug(f"ADB pre-check skipped/failed: {e}")
        return None

    def execute_step_sync(self, step_data: dict, capture_screenshot: bool = False, db=None, user_id=None) -> dict:
        """Executa um passo nativo no Appium/Cloud com suporte a retentativas e resolução de variáveis."""
        props = dict(step_data.get('properties', {}) or {})
        max_attempts = max(1, int(props.get('retries', 0) or 0) + 1)

        # Merge persistent session variables with any step-level override
        if not hasattr(self, '_variables') or self._variables is None:
            self._variables = {}
        step_vars = step_data.get('variables') if isinstance(step_data, dict) else None
        if isinstance(step_vars, dict) and step_vars:
            for k, v in step_vars.items():
                norm_k = str(k).strip().upper() if isinstance(k, str) else k
                if norm_k not in self._variables:
                    self._variables[norm_k] = v

        step_type = step_data.get('type')
        skip_keys = {'extracts', 'extractions', 'variable', 'variable_name', 'target_variable', 'var_name'}
        if step_type in ('extract', 'extract_text', 'getText', 'getAttribute'):
            skip_keys.add('value')

        if self._variables:
            try:
                from app.services.variable_resolver import replace_vars_in_data
                props = replace_vars_in_data(props, self._variables, skip_keys=skip_keys)
                step_data = {**step_data, 'properties': props}
            except Exception as var_err:
                logger.warning(f"📱 Variable interpolation warning: {var_err}")

        last_result = None
        for attempt in range(max_attempts):
            last_result = self._execute_step_sync_once(step_data, capture_screenshot=capture_screenshot, db=db, user_id=user_id)
            if last_result.get('status', 500) < 400:
                if attempt > 0:
                    last_result['retry_count'] = attempt
                return last_result
            if attempt < max_attempts - 1:
                logger.info(f"🔄 [Appium] Retrying step '{step_data.get('name', step_data.get('type'))}' (attempt {attempt + 2}/{max_attempts})")
                time.sleep(0.5)
        if last_result is not None and max_attempts > 1:
            last_result['retry_count'] = max_attempts - 1
        return last_result

    def _execute_api_step_sync(self, step_data: dict, props: dict, db=None) -> dict:
        import httpx
        from app.services.flow_executor_service import FlowExecutorService
        from app.services.variable_resolver import replace_vars, replace_vars_in_data
        from app.services.assertion_engine import evaluate_all_assertions
        from app.services.extraction_engine import collect_extract_rules, process_extractions
        from app.services.url_utils import is_internal_protected_url

        variables = getattr(self, '_variables', None) or {}
        method = str(props.get('method') or step_data.get('method') or 'GET').strip().upper()
        raw_url = str(props.get('url') or step_data.get('url') or '').strip()
        url = replace_vars(raw_url, variables)
        if is_internal_protected_url(url):
            raise PermissionError(f"Blocked internal infrastructure URL: {url}")
        url = FlowExecutorService.sanitize_url_for_docker(url)
        if not url:
            raise ValueError("API URL is empty.")

        def _parse_json_list(val):
            if isinstance(val, str):
                try:
                    parsed = json.loads(val)
                    return parsed if isinstance(parsed, list) else []
                except Exception:
                    return []
            return val if isinstance(val, list) else []

        raw_headers = _parse_json_list(props.get('headers') if props.get('headers') is not None else step_data.get('headers'))
        headers = {}
        for h in raw_headers:
            if isinstance(h, dict) and h.get('key'):
                headers[replace_vars(str(h['key']), variables)] = replace_vars(str(h.get('value', '')), variables)

        raw_params = _parse_json_list(props.get('params') if props.get('params') is not None else step_data.get('params'))
        params = {}
        for p in raw_params:
            if isinstance(p, dict) and p.get('key'):
                params[replace_vars(str(p['key']), variables)] = replace_vars(str(p.get('value', '')), variables)

        raw_body = props.get('body') if props.get('body') is not None else step_data.get('body', '')
        if isinstance(raw_body, (dict, list)):
            body_content = json.dumps(replace_vars_in_data(raw_body, variables))
        elif isinstance(raw_body, str) and raw_body:
            body_content = replace_vars(raw_body, variables)
        else:
            body_content = ""

        timeout_ms = int(props.get('timeout') or step_data.get('timeout') or 30000)
        timeout_sec = max(1.0, timeout_ms / 1000.0)
        verify_ssl = bool(props.get('verifySSL', props.get('verify_ssl', False)))

        start_t = time.time()
        with httpx.Client(timeout=timeout_sec, verify=verify_ssl, follow_redirects=True) as client:
            req_kwargs = {"headers": headers, "params": params}
            if body_content and method not in ('GET', 'HEAD'):
                if isinstance(raw_body, (dict, list)) or body_content.strip().startswith(('{', '[')):
                    try:
                        req_kwargs["json"] = json.loads(body_content)
                    except Exception:
                        req_kwargs["content"] = body_content
                else:
                    req_kwargs["content"] = body_content
            resp = client.request(method, url, **req_kwargs)
        duration_ms = int((time.time() - start_t) * 1000)

        resp_headers = dict(resp.headers)
        try:
            resp_json = resp.json()
        except Exception:
            resp_json = None

        raw_assertions = _parse_json_list(props.get('assertions') if props.get('assertions') is not None else step_data.get('assertions'))
        resolved_assertions = replace_vars_in_data(raw_assertions, variables) if raw_assertions else []
        assertion_results, assertions_passed = (
            evaluate_all_assertions(resolved_assertions, resp.status_code, resp_headers, resp_json, resp.text, duration_ms)
            if resolved_assertions else ([], True)
        )
        has_status_assertion = any(
            (a.get('source') or a.get('type') or '').lower() in ('statuscode', 'status', 'status_code')
            for a in resolved_assertions if isinstance(a, dict)
        )
        failed = (bool(resolved_assertions) and not assertions_passed) or (resp.status_code >= 400 and not (has_status_assertion and assertions_passed))

        raw_extracts = collect_extract_rules(props, step_data)
        extracted = {}
        if raw_extracts and not failed:
            extracted = process_extractions(
                raw_extracts,
                resp_headers,
                resp_json,
                self._variables,
                db=db or self._db,
                product_id=self._product_id,
                env_id=self._env_id,
                resp_status=resp.status_code,
                resp_text=resp.text,
            )

        return {
            "status": (400 if resp.status_code < 400 else resp.status_code) if failed else (200 if resp.status_code >= 400 else resp.status_code),
            "reason": "OK" if not failed else "Failed",
            "text": f"{method} {url} -> {resp.status_code}",
            "duration": duration_ms,
            "extracted": extracted,
            "api_result": {
                "status": resp.status_code,
                "headers": resp_headers,
                "body": resp_json if resp_json is not None else resp.text,
                "duration": duration_ms,
                "assertions": assertion_results,
                "assertions_passed": assertions_passed,
                "extracted": extracted,
            },
        }

    def _execute_step_sync_once(self, step_data: dict, capture_screenshot: bool = False, db=None, user_id=None) -> dict:
        """Executa uma tentativa única de passo nativo no Appium/Cloud."""
        self._last_strategy_used = 'standard'
        self._last_healed_selector = None
        step_type = step_data.get('type')
        props = step_data.get('properties', {}) or {}
        step_name = step_data.get('name', step_type)

        step_warning = None

        logger.info(f"📱 [{self._provider or 'appium'}] Executing step: {step_type} — {step_name}")

        try:
            if not hasattr(self, '_variables') or self._variables is None:
                self._variables = {}

            # Non-driver steps (API requests, variable generation, DB, MQ)
            if step_type in ('api_request', 'api_call'):
                return self._execute_api_step_sync(step_data, props, db=db)

            if step_type == 'generate_variable':
                from app.services.variable_resolver import _generate_faker_value
                from app.services.extraction_engine import persist_extracted_vars

                raw_var = props.get('variable') or props.get('variable_name') or props.get('target_variable') or props.get('var_name') or props.get('name') or ''
                var_name = str(raw_var).strip().upper()
                if not var_name:
                    raise Exception("Nome da variável não informado para generate_variable.")

                faker_type = props.get('faker_type') or props.get('fakerType') or props.get('generator')
                faker_opts = props.get('faker_options') or props.get('fakerOptions') or {}
                if faker_type:
                    generated = str(_generate_faker_value(faker_type, faker_opts))
                elif props.get('value') not in (None, ''):
                    generated = str(props.get('value'))
                else:
                    generated = str(uuid.uuid4())

                self._variables[var_name] = generated
                persist_extracted_vars({var_name: generated}, db=db or self._db, product_id=self._product_id, env_id=self._env_id)
                return {
                    "status": 200,
                    "reason": "OK",
                    "text": f"Generated variable {var_name}={generated}",
                    "extracted_value": generated,
                    "extracted": {var_name: generated},
                }

            if step_type in ('db_query', 'database', 'sql_query'):
                from app.services.database_executor_service import DatabaseExecutorService
                from app.services.extraction_engine import persist_extracted_vars

                db_res = DatabaseExecutorService.execute_db_step(step_data, self._variables)
                extracted = {}
                for k, v in (db_res.get('extracted') or {}).items():
                    nk = str(k).strip().upper()
                    if nk and v is not None:
                        s_val = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                        self._variables[nk] = s_val
                        extracted[nk] = s_val
                if extracted:
                    persist_extracted_vars(extracted, db=db or self._db, product_id=self._product_id, env_id=self._env_id)
                return {
                    "status": db_res.get('status', 200),
                    "reason": db_res.get('reason', 'OK'),
                    "text": db_res.get('error') or db_res.get('text', ''),
                    "extracted": extracted,
                }

            if step_type in ('message_queue', 'queue'):
                from app.services.queue_executor_service import QueueExecutorService
                from app.services.extraction_engine import persist_extracted_vars

                mq_res = QueueExecutorService.execute_queue_step(step_data, self._variables)
                extracted = {}
                for k, v in (mq_res.get('extracted') or {}).items():
                    nk = str(k).strip().upper()
                    if nk and v is not None:
                        s_val = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                        self._variables[nk] = s_val
                        extracted[nk] = s_val
                if extracted:
                    persist_extracted_vars(extracted, db=db or self._db, product_id=self._product_id, env_id=self._env_id)
                return {
                    "status": mq_res.get('status', 200),
                    "reason": "OK" if mq_res.get('status') == 200 else "MQ Error",
                    "text": str(mq_res.get('error') or mq_res.get('message') or ''),
                    "extracted": extracted,
                }

            # Log current screen state for debugging physical device mismatches
            if not self._driver:
                logger.warning("📱 No active Appium driver — step cannot be executed.")
                return {
                    "status": 400,
                    "reason": "No Driver",
                    "text": f"Step '{step_type}' failed: No active Appium driver session."
                }
            try:
                window_size = self._driver.get_window_size()
                logger.info(f"📱 [Appium] Screen resolution: {window_size['width']}x{window_size['height']}")
            except: pass

            # Allow grace period for first step to accommodate app cold-boot splash screen
            if getattr(self, '_is_first_step', False):
                self._is_first_step = False
                orig_to = int(props.get('timeout', 5000))
                props['timeout'] = max(orig_to, 30000)
                logger.info(f"📱 [Appium] First step grace period applied: timeout={props['timeout']}ms to accommodate app launch/splash screen")

            if step_type == 'tap':
                selector = self._get_platform_selector(props, allow_value_fallback=False)
                x = props.get('x')
                y = props.get('y')
                if x is not None: x = int(x)
                if y is not None: y = int(y)
                timeout = int(props.get('timeout', 5000))
                target_text = props.get('target_text') or props.get('target_label')
                use_vision_ai = props.get('use_vision_ai', False)
                
                tapped = False
                if not selector and not target_text and (x is None or x <= 0):
                    raise Exception("No identifier, target_text or coordinates provided for click.")

                # Strategy 0: Explicit Vision AI requested (or plain text target without DOM selector)
                if use_vision_ai:
                    logger.info(f"🎨 [Vision AI] Explicit Vision AI requested for target '{target_text or selector}'")
                    vision_coords = self.detect_button_coordinates_from_screenshot(target_text=target_text or selector)
                    if vision_coords:
                        cx, cy = vision_coords
                        step_warning = (
                            "⚠️ Alerta de Boas Práticas: A automação utilizou Visão Computacional na captura de tela em tempo de execução para calcular o ponto de clique."
                        )
                        logger.info(f"🎨 [Vision AI] Screenshot button coordinates generated: ({cx}, {cy})")
                        try:
                            self._driver.execute_script('mobile: clickGesture', {'x': cx, 'y': cy})
                            tapped = True
                        except Exception:
                            try:
                                self._driver.tap([(cx, cy)])
                                tapped = True
                            except Exception: pass

                if not tapped:
                    try:
                        el = self._find_element(selector or target_text, timeout_ms=timeout, step_data=step_data)
                        if el:
                            loc = el.location
                            size = el.size

                            orig_loc = loc
                            orig_size = size
                            orig_cx = orig_loc['x'] + (orig_size['width'] // 2)
                            orig_cy = orig_loc['y'] + (orig_size['height'] // 2)

                            # Auto-promote non-clickable target (e.g., inner TextView inside a modal button) to its clickable container
                            try:
                                if el.get_attribute("clickable") != "true":
                                    ancestors = el.find_elements(AppiumBy.XPATH, "./ancestor::*[@clickable='true']")
                                    if ancestors:
                                        # Pick nearest clickable parent that is not a giant modal dialog or screen container (> 400px height)
                                        small_ancestors = [a for a in ancestors if a.size.get('height', 9999) <= max(350, orig_size['height'] * 3)]
                                        best_ancestor = small_ancestors[-1] if small_ancestors else ancestors[-1]
                                        
                                        # Only replace target coordinates if the ancestor is small/button wrapper
                                        anc_size = best_ancestor.size
                                        if anc_size.get('height', 9999) <= 400:
                                            logger.info(f"🎯 [Appium] Target element is non-clickable ({el.tag_name}); upgrading tap target to parent container: {best_ancestor.tag_name}")
                                            el = best_ancestor
                                            loc = el.location
                                            size = el.size
                                        else:
                                            logger.info(f"🎯 [Appium] Target element is non-clickable ({el.tag_name}); keeping target coordinates ({orig_cx}, {orig_cy}) from inner element")
                            except Exception as parent_err:
                                logger.debug(f"Parent clickable check skipped: {parent_err}")

                            # Check if the element is targeted using a strong unique identifier (resource-id, content-desc, accessibility-id, testID)
                            sel_str = str(selector or '').lower()
                            has_unique_identifier = False
                            if sel_str:
                                if '@content-desc' in sel_str or '@resource-id' in sel_str or '@name' in sel_str or '@accessibility-id' in sel_str or '@id' in sel_str or '@testid' in sel_str:
                                    has_unique_identifier = True
                                elif not sel_str.startswith('/') and not sel_str.startswith('.'):
                                    # Direct Accessibility ID or Resource ID string (e.g. welcome_button, btn_login_entrarEntrar)
                                    has_unique_identifier = True

                            is_compound_container = size.get('height', 0) > 180 and not has_unique_identifier

                            if not has_unique_identifier:
                                # Calculate dynamic runtime coordinates for elements without explicit IDs
                                vision_coords = self.detect_button_coordinates_from_screenshot(
                                    container_bounds={'x': loc['x'], 'y': loc['y'], 'width': size['width'], 'height': size['height']},
                                    target_text=target_text
                                )

                                if vision_coords:
                                    cx, cy = vision_coords
                                    step_warning = (
                                        "⚠️ Alerta de Boas Práticas: Este elemento não possui um identificador exclusivo (ex: resource-id, accessibility-id ou testID) "
                                        "configurado pelo time de desenvolvimento. A automação utilizou Visão Computacional em tempo de execução para interagir."
                                    )
                                    logger.info(f"🎨 [Vision AI] Runtime button coordinates generated for current device: ({cx}, {cy})")
                                elif is_compound_container:
                                    cx = loc['x'] + (size['width'] // 2)
                                    cy = loc['y'] + int(size['height'] * 0.88)
                                    step_warning = (
                                        "⚠️ Alerta de Boas Práticas: O botão está dentro de um container composto sem ID exclusivo. "
                                        "A automação utilizou cálculo inteligente de região de ação."
                                    )
                                    logger.info(f"💡 [Appium] Compound Modal Container detected ({size['width']}x{size['height']}px). Dynamic bottom action target: ({cx}, {cy})")
                                elif isinstance(step_data, dict) and step_data.get('_used_fallback'):
                                    cx = loc['x'] + (size['width'] // 2)
                                    cy = loc['y'] + (size['height'] // 2)
                                    step_warning = (
                                        "⚠️ Alerta de Boas Práticas: O elemento não possui um identificador exclusivo (resource-id/testID). "
                                        "A automação utilizou Fallback por Texto para localizá-lo."
                                    )
                                else:
                                    cx = loc['x'] + (size['width'] // 2)
                                    cy = loc['y'] + (size['height'] // 2)
                                    logger.info(f"🎯 [Appium] Dynamic runtime element center target: ({cx}, {cy})")
                            else:
                                cx = loc['x'] + (size['width'] // 2)
                                cy = loc['y'] + (size['height'] // 2)
                                logger.info(f"🎯 [Appium] Element with unique identifier '{selector}' targeted directly at ({cx}, {cy}). No warning needed.")

                            platform = str(self._driver.capabilities.get('platformName', 'android')).lower()

                            target_el = el

                            if platform == 'ios':
                                # iOS Strategy 1: Direct native element click (XCUITest synthesizes real touch tap)
                                try:
                                    target_el.click()
                                    tapped = True
                                    logger.info(f"🎯 [Appium iOS] Direct native target_el.click() succeeded for '{selector}'")
                                except Exception as click_err:
                                    logger.warning(f"⚠️ [Appium iOS] Direct native target_el.click() failed ({click_err}), trying coordinate fallback")

                                # iOS Strategy 2: Physical W3C coordinate tap at (cx, cy)
                                if not tapped:
                                    try:
                                        self._driver.tap([(cx, cy)])
                                        tapped = True
                                        logger.info(f"📍 [Appium iOS] Physical W3C tap at ({cx}, {cy}) succeeded for '{selector}'")
                                    except Exception as tap_err:
                                        logger.warning(f"⚠️ [Appium iOS] Physical W3C tap failed: {tap_err}")
                            else:
                                # Android Strategy 1: Direct Native Accessibility Element Click (target_el.click())
                                # Invokes native Android AccessibilityNodeInfo ACTION_CLICK directly on target element.
                                try:
                                    target_el.click()
                                    tapped = True
                                    logger.info(f"🎯 [Appium Android] Direct native target_el.click() succeeded for '{selector}'")
                                except Exception as click_err:
                                    logger.warning(f"⚠️ [Appium Android] Direct native target_el.click() failed: {click_err}")

                                # Android Strategy 2: Appium 2.x Native Touch Gesture on Element ID
                                if not tapped:
                                    try:
                                        self._driver.execute_script('mobile: clickGesture', {'elementId': target_el.id})
                                        tapped = True
                                        logger.info(f"🎯 [Appium Android] mobile: clickGesture on elementId succeeded for '{selector}'")
                                    except Exception as g_id_err:
                                        logger.warning(f"⚠️ [Appium Android] mobile: clickGesture on elementId failed: {g_id_err}")

                                # Android Strategy 3: Original element click (if target_el was upgraded from el)
                                if not tapped and target_el != el:
                                    try:
                                        el.click()
                                        tapped = True
                                        logger.info(f"🎯 [Appium Android] Original el.click() fallback succeeded for '{selector}'")
                                    except Exception:
                                        pass

                                # Android Strategy 4: Physical Hardware Touch Tap (mobile: clickGesture) at Center Coordinates (cx, cy)
                                if not tapped:
                                    try:
                                        self._driver.execute_script('mobile: clickGesture', {'x': cx, 'y': cy})
                                        tapped = True
                                        logger.info(f"📍 [Appium Android] Physical touch tap (mobile: clickGesture) at ({cx}, {cy}) succeeded for '{selector}'")
                                    except Exception as g_err:
                                        logger.warning(f"⚠️ [Appium Android] Physical clickGesture at ({cx}, {cy}) failed: {g_err}")

                                # Android Strategy 5: W3C Hardware Touch Tap at (cx, cy)
                                if not tapped:
                                    try:
                                        self._driver.tap([(cx, cy)])
                                        tapped = True
                                        logger.info(f"📍 [Appium Android] W3C hardware tap at ({cx}, {cy}) succeeded for '{selector}'")
                                    except Exception as tap_err:
                                        logger.warning(f"⚠️ [Appium Android] W3C hardware tap at ({cx}, {cy}) failed: {tap_err}")

                            # 6. Fallback: Recorded static coordinates (x, y)
                            if not tapped and x is not None and y is not None and x > 0 and y > 0:
                                try:
                                    logger.info(f"📍 [Appium] Trying static recorded coordinates ({x}, {y}) as fallback")
                                    self._driver.execute_script('mobile: clickGesture', {'x': int(x), 'y': int(y)})
                                    tapped = True
                                except Exception:
                                    try:
                                        self._driver.tap([(int(x), int(y))])
                                        tapped = True
                                    except Exception:
                                        pass

                            # 7. Fallback: Check for inner clickable child nodes inside container
                            if not tapped:
                                try:
                                    inner_buttons = el.find_elements(AppiumBy.XPATH, ".//android.widget.Button | .//*[@clickable='true']")
                                    if inner_buttons:
                                        inner_buttons[-1].click()
                                        tapped = True
                                        logger.info("🎯 [Appium] Clicked inner clickable child element inside container")
                                except Exception:
                                    pass
                    except Exception as sel_err:
                        logger.warning(f"⚠️ [Appium] Element '{selector}' not found in DOM ({sel_err}).")
                        # Vision AI Fallback on Screenshot ONLY when explicit use_vision_ai is True
                        if not tapped and use_vision_ai:
                            logger.info(f"🎨 [Vision AI] Attempting fallback for '{selector}'...")
                            query_target = target_text
                            if not query_target and selector:
                                raw_s = str(selector)
                                q_matches = re.findall(r"['\"]([^'\"]+)['\"]", raw_s)
                                query_target = " ".join(q_matches) if q_matches else raw_s
                                query_target = re.sub(r'Guia \d+ de \d+|Tab \d+ of \d+', '', query_target, flags=re.IGNORECASE).strip()
                                query_target = " ".join(query_target.split())

                            vision_coords = self.detect_button_coordinates_from_screenshot(target_text=query_target)
                            if vision_coords:
                                cx, cy = vision_coords
                                step_warning = (
                                    "⚠️ Alerta de Boas Práticas: O elemento não foi encontrado no DOM. A automação utilizou Visão Computacional na captura de tela para clicar."
                                )
                                logger.info(f"🎨 [Vision AI Fallback] Screenshot tap executed at ({cx}, {cy}) for '{query_target}'")
                                try:
                                    self._driver.execute_script('mobile: clickGesture', {'x': cx, 'y': cy})
                                    tapped = True
                                except Exception:
                                    try:
                                        self._driver.tap([(cx, cy)])
                                        tapped = True
                                    except Exception: pass

                if not tapped:
                    raise Exception(f"Element with identifier '{selector}' not found on device.")
                
                time.sleep(0.05)

            elif step_type == 'long_press':
                from appium.webdriver.common.touch_action import TouchAction
                selector = self._get_platform_selector(props, allow_value_fallback=False)
                duration_ms = int(props.get('duration', 2000))
                timeout = int(props.get('timeout', 5000))
                el = self._find_element(selector, timeout_ms=timeout, step_data=step_data)
                if el:
                    action = TouchAction(self._driver)
                    action.long_press(el, duration=duration_ms).release().perform()
                else:
                    raise Exception(f"Element '{selector}' not found for long_press.")

            elif step_type == 'type':
                selector = self._get_platform_selector(props, allow_value_fallback=False)
                raw_value = str(props.get('value', ''))
                variables = getattr(self, '_variables', None) or (step_data.get('variables', {}) if isinstance(step_data, dict) else {})
                try:
                    from app.services.variable_resolver import replace_vars
                    value = replace_vars(raw_value, variables)
                except Exception as var_err:
                    logger.warning(f"⚠️ [Appium] Variable resolution skipped for '{raw_value}': {var_err}")
                    value = raw_value

                timeout = int(props.get('timeout', 5000))
                
                if not selector:
                    raise Exception("No identifier or selector provided for type.")

                el = self._find_element(selector, timeout_ms=timeout, step_data=step_data)
                if not el:
                    raise Exception(f"Element with identifier '{selector}' not found for typing.")

                # Verify that the matched element actually contains recorded (x, y) coordinates if provided;
                # ONLY override when the selector is generic/positional (e.g. //android.widget.EditText) so
                # semantic selectors ('CPF', //*[@hint='Senha']) are never hijacked across different screen resolutions.
                tx = props.get('x')
                ty = props.get('y')
                sel_str = str(selector or '').strip()
                is_generic_input_selector = (
                    '@' not in sel_str
                    and ('EditText' in sel_str or 'TextField' in sel_str or '[' in sel_str)
                )
                if tx is not None and ty is not None and is_generic_input_selector:
                    try:
                        tx_f, ty_f = float(tx), float(ty)
                        loc = el.location
                        sz = el.size
                        in_bounds = (
                            (loc['x'] - 10) <= tx_f <= (loc['x'] + sz['width'] + 10)
                            and (loc['y'] - 10) <= ty_f <= (loc['y'] + sz['height'] + 10)
                        )
                        if not in_bounds:
                            from appium.webdriver.common.appiumby import AppiumBy
                            candidates = self._driver.find_elements(
                                AppiumBy.XPATH,
                                "//android.widget.EditText | //XCUIElementTypeTextField | //XCUIElementTypeSecureTextField"
                            )
                            matched_by_coords = None
                            for cand in candidates:
                                try:
                                    cloc = cand.location
                                    csz = cand.size
                                    if (
                                        (cloc['x'] - 10) <= tx_f <= (cloc['x'] + csz['width'] + 10)
                                        and (cloc['y'] - 10) <= ty_f <= (cloc['y'] + csz['height'] + 10)
                                    ):
                                        matched_by_coords = cand
                                        break
                                except Exception:
                                    continue
                            if matched_by_coords is not None:
                                logger.info(f"🎯 [Appium] Selector '{selector}' was out of bounds for ({tx_f}, {ty_f}); switched to exact input at coordinates.")
                                el = matched_by_coords
                    except Exception as bounds_err:
                        logger.debug(f"Bounds verification skipped for '{selector}': {bounds_err}")

                # If located element is a container (ViewGroup, View, etc.), search for inner editable EditText/TextField
                try:
                    from appium.webdriver.common.appiumby import AppiumBy
                    tag_or_cls = (el.tag_name or el.get_attribute('className') or '').lower()
                    if 'edittext' not in tag_or_cls and 'textfield' not in tag_or_cls:
                        inner_inputs = el.find_elements(AppiumBy.XPATH, ".//android.widget.EditText | .//XCUIElementTypeTextField | .//XCUIElementTypeSecureTextField | .//*[@class='android.widget.EditText']")
                        if inner_inputs:
                            el = inner_inputs[0]
                            logger.info(f"🎯 [Appium] Extracted inner editable input element from container '{selector}'")
                except Exception as inner_err:
                    logger.debug(f"Inner input search skipped: {inner_err}")

                # Clear text first if clear_first / clear_before_type property is requested
                if props.get('clear_first') or props.get('clear_before_type'):
                    logger.info("🧹 [Appium] clear_first flag set: clearing field before typing...")
                    self._clear_element_text(el)

                def is_password_or_masked(target_el, observed_text):
                    try:
                        if str(target_el.get_attribute('password') or '').lower() == 'true':
                            return True
                    except Exception:
                        pass
                    if observed_text and all(ch in ('•', '*', '●') for ch in observed_text):
                        return True
                    return False

                def is_typed_successfully():
                    clean_val = value.strip()
                    if not clean_val:
                        return True
                    try:
                        now_text = (el.text or el.get_attribute('text') or el.get_attribute('value') or '').strip()
                        act_text = ''
                        try:
                            active_el = self._driver.switch_to.active_element
                            if active_el:
                                act_text = (active_el.text or active_el.get_attribute('text') or active_el.get_attribute('value') or '').strip()
                        except Exception:
                            pass

                        # Password / masked fields render bullets (•••) instead of plaintext;
                        # verify by masked character count so we don't clear & retype 5 times.
                        if is_password_or_masked(el, now_text) and len(now_text) >= len(clean_val):
                            return True
                        if act_text and is_password_or_masked(el, act_text) and len(act_text) >= len(clean_val):
                            return True

                        # Strict match: clean_val must be contained in now_text or act_text (case-sensitive)
                        if clean_val in now_text or clean_val in act_text:
                            return True
                        
                        # Match digits ONLY if the input value is purely numeric (e.g. CPF / CNPJ / phone)
                        # If value contains letters (like passwords or names), strict case match is required.
                        has_letters = any(c.isalpha() for c in clean_val)
                        if not has_letters:
                            digits_val = ''.join(c for c in clean_val if c.isdigit())
                            if len(digits_val) >= 3:
                                digits_now = ''.join(c for c in now_text if c.isdigit())
                                digits_act = ''.join(c for c in act_text if c.isdigit())
                                if digits_val in digits_now or digits_val in digits_act:
                                    return True
                    except Exception:
                        pass
                    return False

                # Hardware Keycode Typing Helper (Forces React Native / Android to trigger onChangeText and render visual text)
                def type_hardware_keycodes(val_str):
                    for char in val_str:
                        kc = None
                        metastate = 0
                        if char.isdigit():
                            kc = 7 + int(char)
                        elif 'a' <= char <= 'z':
                            kc = 29 + (ord(char) - ord('a'))
                        elif 'A' <= char <= 'Z':
                            kc = 29 + (ord(char.lower()) - ord('a'))
                            metastate = 1  # META_SHIFT_ON for uppercase letters
                        elif char == ' ':
                            kc = 62
                        elif char == '@':
                            kc = 77
                        elif char == '.':
                            kc = 56
                        elif char == '-':
                            kc = 69
                        
                        if kc is not None:
                            try:
                                if metastate > 0:
                                    self._driver.press_keycode(kc, metastate)
                                else:
                                    self._driver.press_keycode(kc)
                                time.sleep(0.03)
                            except Exception:
                                pass

                # Focus the element by tapping center
                try:
                    loc = el.location
                    size = el.size
                    cx = loc['x'] + (size['width'] // 2)
                    cy = loc['y'] + (size['height'] // 2)
                    self._driver.tap([(cx, cy)])
                except Exception:
                    try:
                        el.click()
                    except Exception:
                        pass
                time.sleep(0.2)

                typed_success = False
                try:
                    before_text = (el.text or el.get_attribute('text') or el.get_attribute('value') or '').strip()
                except Exception:
                    before_text = ''

                def _can_use_hardware_keycodes(val_str):
                    return bool(val_str) and all(
                        ch.isdigit() or ('a' <= ch <= 'z') or ('A' <= ch <= 'Z') or ch in (' ', '@', '.', '-')
                        for ch in val_str
                    )

                def _did_text_change():
                    try:
                        now_t = (el.text or el.get_attribute('text') or el.get_attribute('value') or '').strip()
                        return bool(now_t) and now_t != before_text
                    except Exception:
                        return False

                # Strategy 1 (Primary): Direct send_keys — fast, universal, no repeated clear/retype
                try:
                    el.send_keys(value)
                    time.sleep(0.2)
                    if is_typed_successfully() or _did_text_change():
                        typed_success = True
                        logger.info(f"⌨️ [Appium] Direct send_keys verified for '{selector}'")
                    elif not before_text and _can_use_hardware_keycodes(value):
                        # Some React Native / Flutter EditTexts ignore send_keys when empty; try hardware keycodes once without clearing
                        type_hardware_keycodes(value)
                        time.sleep(0.2)
                        if is_typed_successfully() or _did_text_change():
                            typed_success = True
                            logger.info(f"⌨️ [Appium] Hardware Keycode fallback verified for '{selector}'")
                except Exception as e1:
                    logger.warning(f"⚠️ [Appium] Direct send_keys failed on '{selector}': {e1}")

                # Strategy 2 (Fallback only if send_keys raised): set_value / set_text
                if not typed_success:
                    try:
                        if hasattr(el, 'set_value'):
                            el.set_value(value)
                        elif hasattr(self._driver, 'set_value'):
                            self._driver.set_value(el, value)
                        time.sleep(0.2)
                        if is_typed_successfully() or _did_text_change():
                            typed_success = True
                            logger.info(f"⌨️ [Appium] set_value verified for '{selector}'")
                    except Exception as e2:
                        logger.warning(f"⚠️ [Appium] set_value failed: {e2}")

                # Strategy 3 (Fallback): Active element send_keys
                if not typed_success:
                    try:
                        active_el = self._driver.switch_to.active_element
                        if active_el:
                            active_el.send_keys(value)
                            time.sleep(0.2)
                            if is_typed_successfully() or _did_text_change():
                                typed_success = True
                                logger.info(f"⌨️ [Appium] Active element send_keys verified for '{selector}'")
                    except Exception as e3:
                        logger.warning(f"⚠️ [Appium] Active element send_keys failed: {e3}")

                # Strategy 4 (Last resort): Hardware Keycodes
                if not typed_success and _can_use_hardware_keycodes(value):
                    try:
                        type_hardware_keycodes(value)
                        time.sleep(0.2)
                        if is_typed_successfully() or _did_text_change():
                            typed_success = True
                            logger.info(f"⌨️ [Appium] Hardware Keycode last-resort verified for '{selector}'")
                    except Exception as ekc:
                        logger.warning(f"⚠️ [Appium] Hardware Keycode typing failed on '{selector}': {ekc}")

                # Strategy 6: Mobile shell ADB input text (Android)
                if not typed_success:
                    self._clear_element_text(el)
                    try:
                        adb_value = value.replace(' ', '%s')
                        self._driver.execute_script('mobile: shell', {'command': 'input text', 'args': [adb_value]})
                        time.sleep(0.25)
                        if is_typed_successfully():
                            typed_success = True
                            logger.info(f"⌨️ [Appium] ADB shell input text verified for '{selector}'")
                    except Exception as e5:
                        logger.warning(f"⚠️ [Appium] ADB shell input text failed: {e5}")

                if not typed_success:
                    now_val = ''
                    try:
                        now_val = (el.text or el.get_attribute('text') or el.get_attribute('value') or '')
                    except Exception:
                        pass
                    raise Exception(f"Falha ao digitar '{value}' no elemento '{selector}'. O texto do campo permaneceu '{now_val}'.")

                # Force React Native / Flutter component visual refresh
                try:
                    self._driver.execute_script('mobile: performEditorAction', {'action': 'normal'})
                except Exception:
                    pass

            elif step_type == 'clear_field':
                selector = self._get_platform_selector(props)
                timeout = int(props.get('timeout', 5000))
                el = self._find_element(selector, timeout_ms=timeout, step_data=step_data)
                if el:
                    self._clear_element_text(el)
                else:
                    raise Exception(f"Element '{selector}' not found for clear_field after {timeout}ms")

            elif step_type == 'hide_keyboard':
                try:
                    self._driver.hide_keyboard()
                except Exception:
                    pass  # Already hidden

            elif step_type == 'swipe':
                direction = props.get('direction', 'up')
                distance_pct = int(props.get('distance', 50)) / 100.0
                duration_ms = int(props.get('duration', 800))
                size = self._driver.get_window_size()
                w, h = size['width'], size['height']
                cx = w // 2
                swipe_map = {
                    'up':    (cx, int(h * 0.7), cx, int(h * (0.7 - distance_pct))),
                    'down':  (cx, int(h * 0.3), cx, int(h * (0.3 + distance_pct))),
                    'left':  (int(w * 0.8), h // 2, int(w * (0.8 - distance_pct)), h // 2),
                    'right': (int(w * 0.2), h // 2, int(w * (0.2 + distance_pct)), h // 2),
                }
                sx, sy, ex, ey = swipe_map.get(direction, swipe_map['up'])
                self._driver.swipe(sx, sy, ex, ey, duration_ms)

            elif step_type == 'scroll_to':
                selector = self._get_platform_selector(props)
                platform = str(self._driver.capabilities.get('platformName', 'android')).lower()
                if platform == 'ios':
                    self._driver.execute_script("mobile: scroll", {"direction": "down"})
                else:
                    from appium.webdriver.common.appiumby import AppiumBy
                    try:
                        self._driver.find_element(AppiumBy.ANDROID_UIAUTOMATOR,
                            f'new UiScrollable(new UiSelector().scrollable(true))'
                            f'.scrollIntoView(new UiSelector().descriptionContains("{selector}"))')
                    except Exception:
                        # Fallback: scroll until element appears
                        el = self._find_element(selector)
                        if el:
                            self._driver.execute_script("mobile: scrollGesture", {
                                "elementId": el.id, "direction": "down", "percent": 0.75
                            })

            elif step_type == 'drag_drop':
                from appium.webdriver.common.touch_action import TouchAction
                src_sel = props.get('selector', '')
                tgt_sel = props.get('target', '')
                duration_ms = int(props.get('duration', 1000))
                timeout = int(props.get('timeout', 5000))
                src = self._find_element(src_sel, timeout_ms=timeout)
                tgt = self._find_element(tgt_sel, timeout_ms=timeout)
                if src and tgt:
                    action = TouchAction(self._driver)
                    action.long_press(src, duration=duration_ms).move_to(tgt).release().perform()
                else:
                    raise Exception(f"Drag item '{src_sel}' or drop target '{tgt_sel}' not found after {timeout}ms")

            elif step_type == 'pinch':
                scale = float(props.get('scale', 0.5))
                self._driver.execute_script("mobile: pinchCloseGesture", {
                    "elementId": None, "percent": min(scale, 1.0), "speed": 2500
                })

            elif step_type == 'zoom':
                scale = float(props.get('scale', 1.5))
                self._driver.execute_script("mobile: pinchOpenGesture", {
                    "elementId": None, "percent": min(scale / 3.0, 1.0), "speed": 2500
                })

            elif step_type == 'rotate':
                orientation_map = {
                    'portrait': 'PORTRAIT',
                    'landscape': 'LANDSCAPE',
                    'portrait_reverse': 'PORTRAIT',
                    'landscape_reverse': 'LANDSCAPE',
                }
                orientation = orientation_map.get(
                    props.get('orientation', 'portrait').lower(), 'PORTRAIT')
                self._driver.orientation = orientation
                logger.info(f"📱 Rotated to {orientation}")

            elif step_type == 'shake':
                self._driver.shake()

            elif step_type == 'back_button':
                platform = str(self._driver.capabilities.get('platformName', 'android')).lower()
                if platform == 'ios':
                    self._driver.execute_script('mobile: swipe', {'direction': 'right'})
                else:
                    self._driver.press_keycode(4)  # Android KEYCODE_BACK

            elif step_type == 'home_button':
                platform = str(self._driver.capabilities.get('platformName', 'android')).lower()
                if platform == 'ios':
                    self._driver.execute_script('mobile: pressButton', {'name': 'home'})
                else:
                    self._driver.press_keycode(3)  # Android KEYCODE_HOME

            elif step_type == 'set_location':
                lat = float(props.get('latitude', -23.5505))
                lon = float(props.get('longitude', -46.6333))
                self._driver.set_location(lat, lon, 0)
                logger.info(f"📍 Location set to ({lat}, {lon})")

            elif step_type == 'assert':
                try:
                    self._driver.hide_keyboard()
                except Exception:
                    pass
                selector = self._get_platform_selector(props)
                operator = props.get('operator', 'visible')
                expected = props.get('value', '')
                el = self._find_element(selector, step_data=step_data)

                if operator in ('visible', 'displayed', 'exists'):
                    if not el or not el.is_displayed():
                        raise AssertionError(f"Element '{selector}' is not visible")
                elif operator in ('not_visible', 'not_displayed', 'not_exists'):
                    if el and el.is_displayed():
                        raise AssertionError(f"Element '{selector}' should not be visible")
                elif operator in ('contains', 'text_contains'):
                    if el:
                        actual = el.text or el.get_attribute("content-desc") or ""
                        if expected not in actual:
                            raise AssertionError(f"Expected '{expected}' in '{actual}'")
                elif operator in ('equals', 'text_equals', 'value_equals'):
                    if el:
                        actual = el.text or el.get_attribute("content-desc") or ""
                        if actual != expected:
                            raise AssertionError(f"Expected '{expected}', got '{actual}'")
                elif operator == 'enabled':
                    if not el or not el.is_enabled():
                        raise AssertionError(f"Element '{selector}' is not enabled")
                elif operator == 'disabled':
                    if not el:
                        raise AssertionError(f"Element '{selector}' not found to verify disabled state")
                    if el.is_enabled():
                        raise AssertionError(f"Element '{selector}' should be disabled")

            elif step_type == 'assert_visual':
                try:
                    self._driver.hide_keyboard()
                except Exception:
                    pass
                import base64
                import numpy as np
                import cv2

                selector = self._get_platform_selector(props)
                base_image_b64 = props.get('base_image_b64', '')
                tolerance = float(props.get('tolerance', 5.0)) # Note: Lower is stricter. With OpenCV, we use matching threshold

                if not base_image_b64:
                    raise AssertionError("No base image provided for visual assertion")

                # Get element screenshot or full screenshot
                el = self._find_element(selector, step_data=step_data) if selector else None
                
                try:
                    if el:
                        # Capture element only
                        current_b64 = el.screenshot_as_base64
                    else:
                        # Full screen if no selector
                        current_b64 = self._driver.get_screenshot_as_base64()
                        
                    # Decode images
                    base_bytes = base64.b64decode(base_image_b64.split(',')[1] if ',' in base_image_b64 else base_image_b64)
                    current_bytes = base64.b64decode(current_b64)
                    
                    # Convert to numpy arrays for OpenCV
                    nparr_base = np.frombuffer(base_bytes, np.uint8)
                    nparr_curr = np.frombuffer(current_bytes, np.uint8)
                    
                    img_base = cv2.imdecode(nparr_base, cv2.IMREAD_COLOR)
                    img_curr = cv2.imdecode(nparr_curr, cv2.IMREAD_COLOR)
                    
                    # If sizes differ, OpenCV matchTemplate expects template to be smaller or equal
                    # So we use resize if necessary, or just compute similarity if same size.
                    if img_base.shape != img_curr.shape:
                        logger.warning(f"Resizing captured image {img_curr.shape} to base image {img_base.shape}")
                        img_curr = cv2.resize(img_curr, (img_base.shape[1], img_base.shape[0]))
                    
                    # Convert to grayscale for better structure matching
                    gray_base = cv2.cvtColor(img_base, cv2.COLOR_BGR2GRAY)
                    gray_curr = cv2.cvtColor(img_curr, cv2.COLOR_BGR2GRAY)
                    
                    # Template Matching
                    res = cv2.matchTemplate(gray_curr, gray_base, cv2.TM_CCOEFF_NORMED)
                    min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(res)
                    
                    # max_val is the accuracy (1.0 is perfect match)
                    similarity_pct = max_val * 100.0
                    diff_pct = 100.0 - similarity_pct
                    
                    logger.info(f"Visual similarity: {similarity_pct:.2f}% (Diff: {diff_pct:.2f}%, Tolerance: {tolerance}%)")
                    
                    if diff_pct > tolerance:
                        raise AssertionError(f"Visual mismatch: Image differs by {diff_pct:.2f}% (max allowed is {tolerance}%)")
                except AssertionError as ae:
                    raise ae
                except Exception as ex:
                    logger.error(f"Error during OpenCV visual assert: {ex}")
                    raise AssertionError(f"Failed to perform OpenCV visual comparison: {ex}")

            elif step_type == 'wait':
                delay = int(props.get('timeout', 1000))
                time.sleep(delay / 1000.0)

            elif step_type == 'screenshot':
                if self._driver:
                    screenshot_b64 = self._driver.get_screenshot_as_base64()
                    s_url = self._save_screenshot(screenshot_b64, "manual")
                    if s_url:
                        return {
                            "status": 200,
                            "reason": "OK",
                            "text": f"Screenshot captured [Screenshot: {s_url}]",
                            "screenshot_b64": screenshot_b64
                        }
                    else:
                        raise Exception("Failed to save screenshot.")

            elif step_type == 'install_app':
                apk_path = props.get('apk_path', '')
                if apk_path:
                    self._driver.install_app(apk_path)
                    logger.info(f"📦 [Appium] Installed app: {apk_path}")

            elif step_type == 'reset_app':
                package_name = props.get('package_name', '') or self._settings.get('app_identifier', '')
                if package_name:
                    try:
                        self._driver.terminate_app(package_name)
                        time.sleep(1)
                        self._driver.activate_app(package_name)
                    except Exception:
                        self._driver.reset()
                else:
                    self._driver.reset()
                logger.info(f"🔄 [Appium] App reset: {package_name}")

            elif step_type == 'launch_app':
                deep_link = props.get('deep_link', '')
                if deep_link.startswith('http') or '://' in deep_link:
                    # It's a deep link URI
                    self._driver.execute_script('mobile: deepLink', {
                        'url': deep_link,
                        'package': self._settings.get('app_identifier', '')
                    })
                elif deep_link:
                    # It's a package name
                    self._driver.activate_app(deep_link)
                logger.info(f"🚀 [Appium] Launched: {deep_link}")

            elif step_type == 'grant_permission':
                permission = props.get('permission', 'android.permission.CAMERA')
                package = self._settings.get('app_identifier', '')
                if package:
                    self._driver.execute_script('mobile: changePermissions', {
                        'permissions': [permission],
                        'action': 'grant',
                        'appPackage': package
                    })
                    logger.info(f"🛡️ [Appium] Granted: {permission} to {package}")

            elif step_type == 'mock_network':
                profile = props.get('network_profile', '4g')
                network_map = {
                    '4g':      {'upload': 10240, 'download': 10240, 'latency': 20,   'offline': False},
                    '3g':      {'upload': 384,   'download': 384,   'latency': 100,  'offline': False},
                    '2g':      {'upload': 64,    'download': 64,    'latency': 300,  'offline': False},
                    'edge':    {'upload': 30,    'download': 80,    'latency': 400,  'offline': False},
                    'offline': {'upload': 0,     'download': 0,     'latency': 0,    'offline': True},
                    'reset':   {'upload': 10240, 'download': 10240, 'latency': 0,    'offline': False},
                }
                settings = network_map.get(profile, network_map['4g'])
                try:
                    self._driver.set_network_conditions(**settings)
                    logger.info(f"🌐 [Appium] Network throttled to: {profile}")
                except Exception:
                    # BrowserStack uses different API
                    bs_payload = json.dumps({"action": "setNetworkConditions", "arguments": {"networkProfile": profile}})
                    self._driver.execute_script(f'browserstack_executor: {bs_payload}')

            # ─── BIOMETRICS ───

            elif step_type == 'fingerprint_pass':
                try:
                    # Appium 2.x — UiAutomator2 biometric auth
                    self._driver.execute_script('mobile: fingerprint', {'fingerprintId': 1})
                    logger.info("🪶 [Appium] Biometric: fingerprint accepted.")
                except Exception:
                    # Fallback for emulator ADB
                    self._driver.press_keycode(66)  # KEYCODE_ENTER to confirm biometric

            elif step_type == 'fingerprint_fail':
                try:
                    self._driver.execute_script('mobile: fingerprint', {'fingerprintId': -1})
                    logger.info("🪶 [Appium] Biometric: fingerprint rejected.")
                except Exception:
                    self._driver.press_keycode(4)  # KEYCODE_BACK to cancel biometric prompt

            elif step_type == 'face_id_pass':
                try:
                    # iOS Simulator biometric match
                    self._driver.execute_script('mobile: enrollBiometric', {'isEnabled': True})
                    self._driver.execute_script('mobile: sendBiometricMatch', {'type': 'faceId', 'match': True})
                    logger.info("👀 [Appium] Face ID: accepted.")
                except Exception:
                    logger.warning("Face ID simulation not supported on this driver.")

            elif step_type in ('getText', 'extract', 'extract_text'):
                from app.services.extraction_engine import persist_extracted_vars

                selector = self._get_platform_selector(props, allow_value_fallback=False)
                timeout = int(props.get('timeout', 5000))
                el = self._find_element(selector, timeout_ms=timeout, step_data=step_data)
                if not el:
                    raise Exception(f"Element not found for {step_type}: {selector}")
                extracted = el.text or el.get_attribute("content-desc") or el.get_attribute("label") or el.get_attribute("value") or ""
                var_name = (
                    props.get('variable')
                    or props.get('variable_name')
                    or props.get('target_variable')
                    or props.get('var_name')
                    or props.get('value')
                    or ''
                ).strip().upper()
                extracted_map = {}
                if var_name:
                    self._variables[var_name] = extracted
                    extracted_map[var_name] = extracted
                    persist_extracted_vars(extracted_map, db=db or self._db, product_id=self._product_id, env_id=self._env_id)
                return {
                    "status": 200,
                    "reason": "OK",
                    "text": f"Extracted text: {extracted}",
                    "extracted_value": extracted,
                    "extracted": extracted_map,
                    "healed_selector": getattr(self, '_last_healed_selector', None),
                    "strategy_used": getattr(self, '_last_strategy_used', 'standard'),
                }

            elif step_type == 'getAttribute':
                from app.services.extraction_engine import persist_extracted_vars

                selector = self._get_platform_selector(props, allow_value_fallback=False)
                attr_name = (props.get('attribute') or 'text').strip()
                timeout = int(props.get('timeout', 5000))
                el = self._find_element(selector, timeout_ms=timeout, step_data=step_data)
                if not el:
                    raise Exception(f"Element not found for getAttribute: {selector}")
                extracted = el.get_attribute(attr_name) or ""
                var_name = (
                    props.get('variable')
                    or props.get('variable_name')
                    or props.get('target_variable')
                    or props.get('var_name')
                    or props.get('value')
                    or ''
                ).strip().upper()
                extracted_map = {}
                if var_name:
                    self._variables[var_name] = extracted
                    extracted_map[var_name] = extracted
                    persist_extracted_vars(extracted_map, db=db or self._db, product_id=self._product_id, env_id=self._env_id)
                return {
                    "status": 200,
                    "reason": "OK",
                    "text": f"Extracted {attr_name}: {extracted}",
                    "extracted_value": extracted,
                    "extracted": extracted_map,
                    "healed_selector": getattr(self, '_last_healed_selector', None),
                    "strategy_used": getattr(self, '_last_strategy_used', 'standard'),
                }

            else:
                logger.warning(f"📱 Unsupported step type: {step_type}")

            # --- Capture screenshot on success if requested ---
            screenshot_b64 = None
            if capture_screenshot:
                try:
                    # Small grace period for UI stabilization before screenshot
                    time.sleep(0.05)
                    screenshot_b64 = self._driver.get_screenshot_as_base64()
                except Exception:
                    pass

            text_res = f"Step '{step_type}' executed successfully."
            if step_warning:
                text_res += f" [{step_warning}]"
            if screenshot_b64:
                s_url = self._save_screenshot(screenshot_b64, f"live_{step_type}")
                if s_url:
                    text_res += f" [Screenshot: {s_url}]"

            return {
                "status": 200,
                "reason": "OK",
                "text": text_res,
                "warning": step_warning,
                "screenshot_b64": screenshot_b64,
                "healed_selector": getattr(self, '_last_healed_selector', None),
                "strategy_used": getattr(self, '_last_strategy_used', 'standard'),
            }

        except AssertionError as ae:
            # — Screenshot on Assertion Failure (Grupo 3)
            failure_screenshot = None
            text_res = str(ae)
            if self._driver:
                try:
                    failure_screenshot = self._driver.get_screenshot_as_base64()
                    logger.info("📸 [Appium] Screenshot on failure captured.")
                    s_url = self._save_screenshot(failure_screenshot, "error_assert")
                    if s_url:
                        text_res += f"\n[Screenshot: {s_url}]"
                except Exception:
                    pass

                # Extract native crash diagnostics (logcat / syslog)
                try:
                    from app.services.mobile_diagnostics_service import MobileDiagnosticsService
                    diag = MobileDiagnosticsService.extract_crash_diagnostics(self._driver)
                    if diag and diag.get("summary"):
                        text_res += f"\n[Crash Diagnostics: {diag['summary']}]"
                    if diag and diag.get("log_url"):
                        text_res += f"\n[Forensic Log: {diag['log_url']}]"
                except Exception:
                    pass

            return {
                "status": 400,
                "reason": "Assertion Error",
                "text": text_res,
                "screenshot_b64": failure_screenshot,
            }
        except Exception as e:
            logger.error(f"📱 Step Failed: {e}")
            # — Screenshot on Unexpected Error
            failure_screenshot = None
            text_res = str(e)
            if self._driver:
                try:
                    failure_screenshot = self._driver.get_screenshot_as_base64()
                    s_url = self._save_screenshot(failure_screenshot, "error_fatal")
                    if s_url:
                        text_res += f"\n[Screenshot: {s_url}]"
                except Exception:
                    pass

                # Extract native crash diagnostics (logcat / syslog)
                try:
                    from app.services.mobile_diagnostics_service import MobileDiagnosticsService
                    diag = MobileDiagnosticsService.extract_crash_diagnostics(self._driver)
                    if diag and diag.get("summary"):
                        text_res += f"\n[Crash Diagnostics: {diag['summary']}]"
                    if diag and diag.get("log_url"):
                        text_res += f"\n[Forensic Log: {diag['log_url']}]"
                except Exception:
                    pass

            return {
                "status": 500,
                "reason": "Appium Error",
                "text": text_res,
                "screenshot_b64": failure_screenshot,
            }

    def _find_elements(self, selector: str, timeout_ms: int = 5000):
        """Localiza todos os elementos que combinam com o seletor usando espera explícita."""
        if not self._driver or not selector:
            return []
        try:
            from appium.webdriver.common.appiumby import AppiumBy
            from selenium.webdriver.support.ui import WebDriverWait
            from selenium.webdriver.support import expected_conditions as EC

            timeout_s = max(0.5, timeout_ms / 1000.0)
            wait = WebDriverWait(self._driver, timeout_s)
            
            # Detect proper locator strategy
            if selector.startswith('/') or selector.startswith('('):
                locator = (AppiumBy.XPATH, selector)
            elif ':id/' in selector or '/' in selector:
                locator = (AppiumBy.ID, selector)
            else:
                locator = (AppiumBy.ACCESSIBILITY_ID, selector)

            try:
                # wait.until(EC.presence_of_all_elements_located) can be slow or fail if some elements 
                # are partially off-screen. We'll use a safer approach: wait for at least one, 
                # then return all currently found.
                wait.until(EC.presence_of_element_located(locator))
                return self._driver.find_elements(*locator)
            except:
                # If timeout reached, return empty instead of raising
                return []

        except Exception as e:
            logger.warning(f"📱 Elements search failed: {selector} — {e}")
            return []

    def _attempt_self_healing(self, original_selector: str, step_data: dict) -> str:
        if not step_data or not self._driver:
            return None

        # Consider the flow settings passed via execute_step properties or a global _settings flag
        if not self._settings.get('enable_self_healing', True):
            return None

        from app.services.mobile_healing_service import MobileHealingEngine

        try:
            page_source = self._driver.page_source
        except Exception:
            return None

        return MobileHealingEngine.heal_selector(
            page_source=page_source,
            original_selector=original_selector,
            step_data=step_data
        )

    def _find_element(self, selector: str, timeout_ms: int = 5000, step_data: dict = None):
        """Dynamic multi-strategy element locator with polling until timeout_ms expires."""
        if not self._driver or not selector:
            return None
        
        try:
            from appium.webdriver.common.appiumby import AppiumBy
            from selenium.webdriver.support.ui import WebDriverWait
            from selenium.webdriver.support import expected_conditions as EC
            import time
            import re
            
            clean_selector = " ".join(str(selector).split()) 
            if not clean_selector:
                return None

            start_time = time.time()
            max_duration = max(1.0, timeout_ms / 1000.0)
            deadline = start_time + max_duration
            
            fast_wait = WebDriverWait(self._driver, 0.4)

            scrolled_attempt = False
            alert_check_attempted = False
            while time.time() < deadline:
                elapsed = time.time() - start_time

                # If element not found after 4s, check if an unexpected native system dialog/alert is blocking the screen
                if elapsed > 4.0 and not alert_check_attempted:
                    alert_check_attempted = True
                    try:
                        from app.services.mobile_diagnostics_service import MobileDiagnosticsService
                        if MobileDiagnosticsService.dismiss_system_alerts_if_present(self._driver):
                            time.sleep(0.5)
                    except Exception:
                        pass

                # Only perform gentle scroll down if element is not found after at least 8s and 40% duration,
                # ensuring initial screen loading / splash screen is not disturbed by inadvertent gestures
                if elapsed > 8.0 and elapsed > (max_duration * 0.4) and not scrolled_attempt:
                    scrolled_attempt = True
                    try:
                        size = self._driver.get_window_size()
                        cx_scr, h_scr = size['width'] // 2, size['height']
                        self._driver.swipe(cx_scr, int(h_scr * 0.7), cx_scr, int(h_scr * 0.35), 350)
                        time.sleep(0.25)
                    except Exception:
                        pass

                # 0. Accessibility ID Primary (Direct lookup for Accessibility IDs like 'welcome_button', 'Abastecer')
                try:
                    el = fast_wait.until(EC.presence_of_element_located((AppiumBy.ACCESSIBILITY_ID, clean_selector)))
                    logger.info(f"🎯 [Appium] Found element with ACCESSIBILITY_ID: {clean_selector}")
                    return el
                except Exception:
                    pass

                # 1. Check if selector is a Mobile Class Name (EditText, Button, android.widget.EditText, etc.)
                is_class_name = (
                    clean_selector in ('EditText', 'Button', 'TextView', 'ImageView', 'View', 'ViewGroup', 'CheckBox', 'RadioButton', 'ImageButton') or
                    clean_selector.startswith('android.widget.') or
                    clean_selector.startswith('android.view.') or
                    clean_selector.startswith('XCUIElementType')
                )
                if is_class_name:
                    class_target = clean_selector if ('.' in clean_selector or clean_selector.startswith('XCUI')) else f"android.widget.{clean_selector}"
                    try:
                        el = fast_wait.until(EC.presence_of_element_located((AppiumBy.CLASS_NAME, class_target)))
                        logger.info(f"🎯 [Appium] Found element with Class Name strategy: {class_target}")
                        return el
                    except Exception:
                        try:
                            el = fast_wait.until(EC.presence_of_element_located((AppiumBy.CLASS_NAME, clean_selector)))
                            logger.info(f"🎯 [Appium] Found element with Class Name strategy: {clean_selector}")
                            return el
                        except Exception:
                            pass

                # 2. Explicit XPath (starts with / or ()
                # IMPORTANT: if selector is an XPath expression, ONLY use XPath strategy.
                # Strategies 3-7 embed the raw selector as literal text/ID which corrupts complex
                # XPath expressions (e.g. from TextActionModal with translate/contains) and can
                # produce false-positive matches against unrelated screen elements.
                raw_selector = str(selector)
                clean_selector = " ".join(raw_selector.split())
                is_xpath_expr = clean_selector.startswith('/') or clean_selector.startswith('(')
                if is_xpath_expr:
                    # 2.0: Try exact raw XPath as passed
                    try:
                        el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, raw_selector)))
                        logger.info(f"🎯 [Appium] Found element with exact raw XPath: {raw_selector}")
                        return el
                    except Exception:
                        pass

                    # 2.1: Try collapsed single-space XPath
                    try:
                        if clean_selector != raw_selector:
                            el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, clean_selector)))
                            logger.info(f"🎯 [Appium] Found element with collapsed XPath: {clean_selector}")
                            return el
                    except Exception:
                        pass

                    # 2.2: Extract attribute value & try normalize-space and sub-tokens
                    try:
                        match = re.search(r"@(content-desc|text|label|name|resource-id)=['\"]([^'\"]+)['\"]", raw_selector)
                        if not match:
                            match = re.search(r"@(content-desc|text|label|name|resource-id)=['\"]([^'\"]+)['\"]", clean_selector)

                        if match:
                            attr_name, val = match.groups()
                            val_clean = " ".join(val.split())
                            val_no_tab = re.sub(r'Guia \d+ de \d+|Tab \d+ of \d+', '', val_clean, flags=re.IGNORECASE).strip()

                            # 2.2.a: normalize-space exact match (handles multiple spaces, tabs & newlines in attributes)
                            norm_xpath = f"//*[normalize-space(@{attr_name})='{val_clean}']"
                            try:
                                el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, norm_xpath)))
                                logger.info(f"🎯 [Appium] Found element with normalize-space XPath: {norm_xpath}")
                                return el
                            except Exception:
                                pass

                            # 2.2.b: normalize-space without tab suffix ('Guia 2 de 2')
                            if val_no_tab and val_no_tab != val_clean:
                                norm_notab_xpath = f"//*[contains(normalize-space(@{attr_name}), '{val_no_tab}') or contains(normalize-space(@text), '{val_no_tab}')]"
                                try:
                                    el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, norm_notab_xpath)))
                                    logger.info(f"🎯 [Appium] Found element with normalize-space no-tab XPath: {norm_notab_xpath}")
                                    return el
                                except Exception:
                                    pass

                            # 2.2.c: Case-insensitive normalize-space contains match
                            search_val = val_no_tab if val_no_tab else val_clean
                            search_lower = search_val.lower()
                            ci_xpath = f"//*[contains(translate(normalize-space(@{attr_name}), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{search_lower}') or contains(translate(normalize-space(@text), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{search_lower}')]"
                            try:
                                el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, ci_xpath)))
                                logger.info(f"🎯 [Appium] Found element with case-insensitive normalize-space XPath: {ci_xpath}")
                                return el
                            except Exception:
                                pass

                            # 2.2.d: Sub-word token fallback if multiple words present
                            words = [w for w in re.split(r'\s+', search_val) if len(w) >= 3 and w.lower() not in ('guia', 'tab', 'de', 'of')]
                            if words:
                                first_word = words[0].lower()
                                word_xpath = f"//*[contains(translate(normalize-space(@{attr_name}), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{first_word}') or contains(translate(normalize-space(@text), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{first_word}')]"
                                try:
                                    el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, word_xpath)))
                                    logger.info(f"🎯 [Appium] Found element with sub-word normalize-space XPath: {word_xpath}")
                                    return el
                                except Exception:
                                    pass
                    except Exception as e_norm:
                        logger.debug(f"Normalize space fallback error: {e_norm}")

                    # 2.3: Extract quoted string and try ACCESSIBILITY_ID or combined XPath
                    try:
                        m2 = re.search(r"['\"]([^'\"]{2,})['\"]", clean_selector)
                        if m2:
                            val2 = m2.group(1)
                            val2_no_tab = re.sub(r'Guia \d+ de \d+|Tab \d+ of \d+', '', val2, flags=re.IGNORECASE).strip()
                            try:
                                el = fast_wait.until(EC.presence_of_element_located((AppiumBy.ACCESSIBILITY_ID, val2_no_tab or val2)))
                                logger.info(f"🎯 [Appium] Found element via extracted XPath quote Accessibility ID: '{val2_no_tab or val2}'")
                                return el
                            except Exception:
                                combo = f"//*[@content-desc='{val2_no_tab}' or @text='{val2_no_tab}' or contains(normalize-space(@content-desc), '{val2_no_tab}') or contains(normalize-space(@text), '{val2_no_tab}')]"
                                el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, combo)))
                                logger.info(f"🎯 [Appium] Found element via extracted XPath quote combined: {combo}")
                                return el
                    except Exception:
                        pass
                    elapsed_now = time.time() - start_time
                    time.sleep(0.1 if elapsed_now < 1.5 else (0.2 if elapsed_now < 3.0 else 0.3))
                    continue  # Skip all non-XPath strategies below; keep polling until timeout

                # 3. Package Resource ID (contains :id/ or /)
                if ':id/' in clean_selector or '/' in clean_selector:
                    try:
                        return fast_wait.until(EC.presence_of_element_located((AppiumBy.ID, clean_selector)))
                    except Exception:
                        pass

                # 4. Adaptive Combined XPath (Matches @content-desc, @text, @label, @name, @resource-id, @hint)
                combined_xpath = (
                    f"//*[@content-desc='{clean_selector}' or @text='{clean_selector}' or @label='{clean_selector}' or @name='{clean_selector}' or @resource-id='{clean_selector}' or "
                    f"contains(@content-desc, '{clean_selector}') or contains(@text, '{clean_selector}') or contains(@label, '{clean_selector}') or contains(@resource-id, '{clean_selector}') or "
                    f"@hint='{clean_selector}' or @placeholder='{clean_selector}']"
                )
                try:
                    el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, combined_xpath)))
                    logger.info(f"🎯 [Appium] Found element with adaptive combined XPath: {combined_xpath}")
                    return el
                except Exception:
                    pass

                # 4.1 Sub-Token Extraction for identifiers with underscores/hyphens (e.g. wellcome_button -> wellcome)
                if '_' in clean_selector or '-' in clean_selector:
                    sub_tokens = [t for t in re.split(r'[_:\-]+', clean_selector) if len(t) >= 3 and t.lower() not in ('btn', 'button', 'txt', 'text', 'lbl', 'label')]
                    for sub in sub_tokens:
                        sub_xpath = f"//*[contains(@resource-id, '{sub}') or contains(@content-desc, '{sub}') or contains(@text, '{sub}') or contains(@name, '{sub}')]"
                        try:
                            el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, sub_xpath)))
                            logger.info(f"🎯 [Appium] Found element via sub-token XPath: {sub_xpath}")
                            return el
                        except Exception:
                            pass

                # 5. Short Resource ID
                try:
                    return fast_wait.until(EC.presence_of_element_located((AppiumBy.ID, clean_selector)))
                except Exception:
                    pass

                # 6. Dynamic Multiline & Token Fallback Strategy (Strips accessibility tab suffixes like 'Guia 1 de 2')
                try:
                    raw_sel = str(selector)
                    clean_no_tab = re.sub(r'Guia \d+ de \d+|Tab \d+ of \d+', '', raw_sel, flags=re.IGNORECASE).strip()
                    lines = [l.strip() for l in clean_no_tab.replace(r'\n', '\n').split('\n') if l.strip()]
                    
                    candidates = []
                    if lines:
                        last_line = " ".join(lines[-1].split())
                        first_line = " ".join(lines[0].split())
                        first_two = " ".join(" ".join(lines[:2]).split())
                        if len(last_line) >= 2 and last_line not in candidates:
                            candidates.append(last_line)
                        if len(first_two) >= 3 and first_two not in candidates:
                            candidates.append(first_two)
                        if len(first_line) >= 3 and first_line not in candidates:
                            candidates.append(first_line)
                    
                    for candidate in candidates:
                        token_xpath = f"//*[contains(@content-desc, '{candidate}') or contains(@text, '{candidate}') or contains(@label, '{candidate}') or contains(@name, '{candidate}')]"
                        try:
                            el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, token_xpath)))
                            logger.info(f"🎯 [Appium] Found element with multiline/tab fallback token XPath: {token_xpath}")
                            return el
                        except Exception:
                            pass
                except Exception:
                    pass

                # 7. UIAutomator fallback for Android (plain-text selectors only)
                # Skip if selector looks like an XPath or resource-id to avoid corrupt UiSelector queries
                if not (':id/' in clean_selector or '/' in clean_selector):
                    try:
                        partial_text = clean_selector[:30]
                        uia_strategy = f'new UiSelector().textContains("{partial_text}")'
                        return fast_wait.until(EC.presence_of_element_located((AppiumBy.ANDROID_UIAUTOMATOR, uia_strategy)))
                    except Exception:
                        pass

                # Adaptive polling: 100ms early for fast local response, back off to 300ms
                elapsed_now = time.time() - start_time
                time.sleep(0.1 if elapsed_now < 1.5 else (0.2 if elapsed_now < 3.0 else 0.3))

            # 8. Self-Healing fallback activated automatically when exact lookups fail
            healed_sel = self._attempt_self_healing(clean_selector, step_data)
            if healed_sel:
                try:
                    heal_loc = (AppiumBy.XPATH, healed_sel) if (healed_sel.startswith('/') or healed_sel.startswith('(')) else (AppiumBy.ACCESSIBILITY_ID, healed_sel)
                    el = WebDriverWait(self._driver, 1.5).until(EC.presence_of_element_located(heal_loc))
                    self._last_healed_selector = f"{clean_selector}:::{healed_sel}"
                    self._last_strategy_used = 'self_healing'
                    logger.info(f"🎉 [Self-Healing] Successfully found element with healed selector: {healed_sel}")
                    return el
                except Exception:
                    pass

            # 9. Step-based Dynamic Token Extraction (Extracted directly from step name/description)
            try:
                if step_data:
                    step_props = step_data.get('properties', {})
                    step_name = step_data.get('name', '')
                    step_desc = step_data.get('description', '')
                    
                    # Priority: use target_text from properties (set by TextActionModal) for direct match
                    target_text = step_props.get('target_text', '')
                    if target_text:
                        target_lower = target_text.lower()
                        target_xpath = (
                            f"//*[contains(translate(@text, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{target_lower}') or "
                            f"contains(translate(@content-desc, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{target_lower}') or "
                            f"contains(translate(@label, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{target_lower}')]"
                        )
                        try:
                            el = WebDriverWait(self._driver, 1.5).until(EC.presence_of_element_located((AppiumBy.XPATH, target_xpath)))
                            logger.info(f"🎯 [Target Text Fallback] Found element matching target_text='{target_text}'")
                            if isinstance(step_data, dict): step_data['_used_fallback'] = True
                            return el
                        except Exception:
                            pass
                        # Also try UIAutomator for Android with exact target_text
                        try:
                            uia = f'new UiSelector().textContains("{target_text}")'
                            el = WebDriverWait(self._driver, 1.0).until(EC.presence_of_element_located((AppiumBy.ANDROID_UIAUTOMATOR, uia)))
                            logger.info(f"🎯 [Target Text Fallback] Found element via UIAutomator textContains='{target_text}'")
                            if isinstance(step_data, dict): step_data['_used_fallback'] = True
                            return el
                        except Exception:
                            pass

                    # Fallback: tokenize step name/description, strip punctuation to avoid XPath syntax errors
                    combined_text = f"{step_name} {step_desc}"
                    words = [re.sub(r'[^\w]', '', w) for w in re.split(r'[\s_\-/\"\']+', combined_text)]
                    words = [w for w in words if len(w) >= 3]
                    stopwords = {'tap', 'click', 'clique', 'toque', 'button', 'botao', 'btn', 'element', 'elemento',
                                 'the', 'em', 'no', 'na', 'para', 'type', 'digitar', 'assert', 'verificar'}
                    dynamic_keywords = [w for w in words if w.lower() not in stopwords]
                    for kw in dynamic_keywords:
                        kw_xpath = f"//*[@clickable='true' and (contains(translate(@text, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{kw.lower()}') or contains(translate(@content-desc, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{kw.lower()}'))]"
                        try:
                            el = fast_wait.until(EC.presence_of_element_located((AppiumBy.XPATH, kw_xpath)))
                            logger.info(f"🚀 [Step Keyword Fallback] Found element dynamically matching step keyword '{kw}'")
                            if isinstance(step_data, dict): step_data['_used_fallback'] = True
                            return el
                        except Exception:
                            pass
            except Exception as fb_err:
                logger.warning(f"⚠️ [Step Keyword Fallback] Failed: {fb_err}")

            # Element definitively not found — raise to propagate error correctly
            raise Exception(f"Element '{clean_selector}' not found after {timeout_ms}ms.")

        except Exception as e:
            logger.warning(f"📱 Element not found: {selector} after {timeout_ms}ms — {e}")
            raise

    # ------------------------------------------------------------------
    # Vision AI Button Detection
    # ------------------------------------------------------------------

    def detect_button_coordinates_from_screenshot(self, screenshot_bytes: bytes = None, container_bounds: dict = None, target_text: str = None) -> tuple[int, int] | None:
        """
        Analisa a captura de tela (PNG) e detecta visualmente o contorno do botão
        (retângulo preenchido de cor destacada dentro do container).
        Delega para o MobileVisionService especializado.
        """
        if not self._driver and not screenshot_bytes:
            return None

        from app.services.mobile_vision_service import MobileVisionService

        if not screenshot_bytes and self._driver:
            try:
                screenshot_bytes = self._driver.get_screenshot_as_png()
            except Exception:
                screenshot_bytes = None

        if not screenshot_bytes:
            return None

        page_source = None
        if self._driver:
            try:
                page_source = self._driver.page_source
            except Exception:
                pass

        return MobileVisionService.detect_button_coordinates(
            screenshot_bytes=screenshot_bytes,
            container_bounds=container_bounds,
            target_text=target_text,
            page_source=page_source
        )

    # ------------------------------------------------------------------
    # Video Recording Helpers
    # ------------------------------------------------------------------

    def _start_screen_recording(self):
        """Inicia a gravação da tela do dispositivo móvel via Appium."""
        if not self._driver or not self._video_dir:
            return
        try:
            self._driver.start_recording_screen()
            self._is_recording = True
            logger.info("🎥 [Appium] Gravação de vídeo de tela iniciada com sucesso.")
        except Exception as e:
            self._is_recording = False
            logger.warning(f"⚠️ [Appium] Não foi possível iniciar a gravação de tela: {e}")

    def _stop_screen_recording(self):
        """Para a gravação da tela do dispositivo móvel e salva como MP4."""
        if not self._driver or not self._is_recording or not self._video_dir:
            return
        try:
            import base64
            import os
            raw_b64 = self._driver.stop_recording_screen()
            self._is_recording = False
            if raw_b64:
                os.makedirs(self._video_dir, exist_ok=True)
                video_path = os.path.join(self._video_dir, "mobile_execution.mp4")
                with open(video_path, "wb") as f:
                    f.write(base64.b64decode(raw_b64))
                logger.info(f"🎥 [Appium] Vídeo de gravação salvo com sucesso em: {video_path}")
        except Exception as e:
            logger.warning(f"⚠️ [Appium] Erro ao parar ou salvar vídeo de gravação: {e}")

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    def close_sync(self):
        if self._driver:
            try:
                self._driver.hide_keyboard()
            except Exception:
                pass
            if self._is_recording:
                self._stop_screen_recording()
            try:
                pkg = self._get_package_name()
                if pkg:
                    try:
                        self._driver.terminate_app(pkg)
                        logger.info(f"📱 [Appium] Terminated app '{pkg}' on session close.")
                    except Exception as te:
                        logger.debug(f"terminate_app on close: {te}")
            except Exception:
                pass
            try:
                self._driver.quit()
            except Exception:
                pass
            self._driver = None
            logger.info(f"📱 [{self._provider}] Driver session closed.")

        if getattr(self, '_acquired_device_info', None):
            try:
                from app.services.mobile_device_pool_service import MobileDevicePoolService
                MobileDevicePoolService.release_device(
                    device_id=self._acquired_device_info.get("device_id"),
                    system_port=self._acquired_device_info.get("system_port"),
                    mjpeg_port=self._acquired_device_info.get("mjpeg_port")
                )
                logger.info("📱 [Appium] Released device and ports back to Device Pool.")
            except Exception as pool_rel_err:
                logger.debug(f"Device pool release notice: {pool_rel_err}")
            self._acquired_device_info = None

    async def evaluate_condition(self, cond_cfg: dict) -> bool:
        """Avalia uma condição na tela atual do dispositivo sem lançar exceção quando falso."""
        return await asyncio.to_thread(self.evaluate_condition_sync, cond_cfg)

    def evaluate_condition_sync(self, cond_cfg: dict) -> bool:
        """Avaliação síncrona de condição no Appium sem lançar exceção quando falso."""
        self._last_condition_detail = {}
        if not self._driver or not isinstance(cond_cfg, dict):
            self._last_condition_detail = {"reason": "Driver mobile não iniciado"}
            return False
        cond_type = str(cond_cfg.get("conditionType") or "text_present").lower()
        target = str(cond_cfg.get("target") or "").strip()
        expected_value = str(cond_cfg.get("expectedValue") or "").strip()
        try:
            timeout_ms = max(300, int(float(cond_cfg.get("timeoutMs") or 3000)))
        except (ValueError, TypeError):
            timeout_ms = 3000
        if not target:
            self._last_condition_detail = {"reason": "Alvo vazio"}
            return False

        def _norm_ws(s: str) -> str:
            return re.sub(r"\s+", " ", html.unescape(str(s or ""))).strip().lower()

        norm_target = _norm_ws(target)
        deadline = time.time() + max(0.3, timeout_ms / 1000.0)
        last_actual = ""
        while True:
            current_screen = f"{getattr(self._driver, 'current_package', '') or ''}/{getattr(self._driver, 'current_activity', '') or ''}"
            try:
                if cond_type in ("text_present", "text_not_present"):
                    src = _norm_ws(self._driver.page_source or "")
                    found = norm_target in src
                    if found:
                        last_actual = target
                    if cond_type == "text_present" and found:
                        self._last_condition_detail = {"current_url": current_screen, "actual_value": target, "reason": f"Texto '{target}' encontrado na tela"}
                        return True
                    if cond_type == "text_not_present" and not found:
                        self._last_condition_detail = {"current_url": current_screen, "actual_value": "", "reason": f"Texto '{target}' ausente na tela"}
                        return True
                elif cond_type in ("selector_exists", "selector_not_exists"):
                    el = None
                    try:
                        el = self._find_element(target, timeout_ms=700)
                    except Exception:
                        el = None
                    if cond_type == "selector_exists" and el is not None:
                        self._last_condition_detail = {"current_url": current_screen, "actual_value": "visible", "reason": f"Elemento '{target}' encontrado"}
                        return True
                    if cond_type == "selector_not_exists" and el is None:
                        self._last_condition_detail = {"current_url": current_screen, "actual_value": "not_visible", "reason": f"Elemento '{target}' ausente"}
                        return True
                elif cond_type in ("element_enabled", "element_disabled"):
                    try:
                        el = self._find_element(target, timeout_ms=800)
                        if el is not None:
                            is_enabled = el.is_enabled()
                            last_actual = "enabled" if is_enabled else "disabled"
                            if cond_type == "element_enabled" and is_enabled:
                                self._last_condition_detail = {"current_url": current_screen, "actual_value": last_actual, "reason": "Elemento habilitado"}
                                return True
                            if cond_type == "element_disabled" and not is_enabled:
                                self._last_condition_detail = {"current_url": current_screen, "actual_value": last_actual, "reason": "Elemento desabilitado"}
                                return True
                    except Exception:
                        pass
                elif cond_type in ("element_checked", "element_not_checked"):
                    try:
                        el = self._find_element(target, timeout_ms=800)
                        if el is not None:
                            checked_attr = str(el.get_attribute("checked") or "").lower()
                            selected_attr = str(el.get_attribute("selected") or "").lower()
                            is_checked = checked_attr == "true" or selected_attr == "true"
                            last_actual = "checked" if is_checked else "unchecked"
                            if cond_type == "element_checked" and is_checked:
                                self._last_condition_detail = {"current_url": current_screen, "actual_value": last_actual, "reason": "Elemento marcado"}
                                return True
                            if cond_type == "element_not_checked" and not is_checked:
                                self._last_condition_detail = {"current_url": current_screen, "actual_value": last_actual, "reason": "Elemento desmarcado"}
                                return True
                    except Exception:
                        pass
                elif cond_type in ("element_text_equals", "element_text_contains"):
                    try:
                        el = self._find_element(target, timeout_ms=800)
                        if el is not None:
                            actual_text = ""
                            for candidate in (
                                el.text,
                                el.get_attribute("text"),
                                el.get_attribute("content-desc"),
                                el.get_attribute("label"),
                                el.get_attribute("name"),
                                el.get_attribute("value"),
                            ):
                                if candidate is not None and str(candidate).strip():
                                    actual_text = str(candidate).strip()
                                    break
                            last_actual = actual_text
                            if cond_type == "element_text_equals" and _norm_ws(actual_text) == _norm_ws(expected_value):
                                self._last_condition_detail = {"current_url": current_screen, "actual_value": actual_text, "reason": f"Texto '{actual_text}' igual a '{expected_value}'"}
                                return True
                            if cond_type == "element_text_contains" and _norm_ws(expected_value) in _norm_ws(actual_text):
                                self._last_condition_detail = {"current_url": current_screen, "actual_value": actual_text, "reason": f"Texto '{actual_text}' contém '{expected_value}'"}
                                return True
                    except Exception:
                        pass
                elif cond_type in ("url_contains", "url_not_contains"):
                    last_actual = current_screen
                    matched = target.lower() in current_screen.lower()
                    if cond_type == "url_contains" and matched:
                        self._last_condition_detail = {"current_url": current_screen, "actual_value": current_screen, "reason": f"Tela contém '{target}'"}
                        return True
                    if cond_type == "url_not_contains" and not matched:
                        self._last_condition_detail = {"current_url": current_screen, "actual_value": current_screen, "reason": f"Tela não contém '{target}'"}
                        return True
            except Exception as eval_err:
                logger.debug(f"🔀 [Appium IF] Check attempt notice: {eval_err}")

            if time.time() >= deadline:
                break
            time.sleep(0.35)

        self._last_condition_detail = {
            "current_url": f"{getattr(self._driver, 'current_package', '') or ''}/{getattr(self._driver, 'current_activity', '') or ''}",
            "actual_value": last_actual,
            "reason": f"Condição '{cond_type}' falsa após {timeout_ms}ms (alvo: '{target}')",
        }
        return False

    def capture_screenshot_b64_sync(self):
        if not self._driver:
            return None
        try:
            return self._driver.get_screenshot_as_base64()
        except Exception as err:
            logger.debug(f"📸 [Appium IF] Screenshot warning: {err}")
            return None

    async def capture_screenshot_b64(self):
        return await asyncio.to_thread(self.capture_screenshot_b64_sync)
