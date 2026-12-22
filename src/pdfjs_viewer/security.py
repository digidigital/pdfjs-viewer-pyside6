"""Security manager for QWebEngineView and PDF viewer."""

import os
import platform
import subprocess
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QUrl
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineSettings,
    QWebEngineUrlRequestInterceptor,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from ._platform_utils import _get_clean_subprocess_env
from .config import PDFSecurityConfig
from .ui_translations import get_translations


def _open_url_safely(url: QUrl, handler=None) -> None:
    """Open a URL using a system handler that is safe in frozen / AppImage builds.

    Priority:
      1. ``handler`` callback (if provided by the caller via PDFSecurityConfig)
      2. subprocess + xdg-open/open with cleaned LD_LIBRARY_PATH (frozen builds)
      3. QDesktopServices.openUrl() (non-frozen desktop and Windows)

    Args:
        url: The URL to open.
        handler: Optional callable passed from PDFSecurityConfig.open_url_handler.
    """
    if handler is not None:
        handler(url)
        return

    clean_env = _get_clean_subprocess_env()
    if clean_env is not None:
        # Frozen context (PyInstaller / AppImage): spawn system handler with a
        # clean library-path environment so the browser/mailer is not affected
        # by bundled libraries.
        url_str = url.toString()
        system = platform.system()
        try:
            if system == 'Linux':
                subprocess.Popen(
                    ['xdg-open', url_str],
                    env=clean_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            elif system == 'Darwin':
                subprocess.Popen(
                    ['open', url_str],
                    env=clean_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                QDesktopServices.openUrl(url)
        except Exception:
            QDesktopServices.openUrl(url)
    else:
        QDesktopServices.openUrl(url)


def _norm_path(path: str) -> str:
    """Normalise a file system path for prefix comparisons."""
    return os.path.normcase(os.path.realpath(path))


def _is_within(path: str, root: str) -> bool:
    """True if ``path`` equals ``root`` or lies below it (both normalised)."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        # Different drives on Windows
        return False


# Schemes the viewer page may always request (no network, no file system).
_INTERNAL_SCHEMES = frozenset({"data", "blob", "qrc", "about"})
# Schemes that reach the network.
_REMOTE_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})


class PDFRequestInterceptor(QWebEngineUrlRequestInterceptor):
    """Blocks every request of the viewer page that PDF.js does not need.

    - http(s)/ws(s)/ftp: blocked while ``block_remote_content`` is True.
      WebSocket handshakes are covered as well; they are not subject to
      LocalContentCanAccessRemoteUrls.
    - file://: with ``restrict_file_access`` only the PDF.js installation and
      the files registered via :meth:`set_allowed_files` may be read.
    - data:, blob:, qrc:, about: always allowed.
    - any other scheme: blocked.
    """

    def __init__(self, security_config, pdfjs_root: Optional[str] = None, parent=None):
        super().__init__(parent)
        self._config = security_config
        self._roots = []
        if pdfjs_root:
            self._roots.append(_norm_path(str(pdfjs_root)))
        self._allowed_files = set()

    def set_allowed_files(self, paths: Iterable[str]) -> None:
        """Replace the set of individual files (e.g. the loaded PDF) the page may read."""
        self._allowed_files = {_norm_path(str(p)) for p in paths if p}

    def is_file_allowed(self, local_path: str) -> bool:
        """Check whether the viewer page may read ``local_path``."""
        if not self._config.restrict_file_access:
            return True
        path = _norm_path(local_path)
        if path in self._allowed_files:
            return True
        return any(_is_within(path, root) for root in self._roots)

    def interceptRequest(self, info):
        url = info.requestUrl()
        scheme = url.scheme().lower()
        if scheme in _INTERNAL_SCHEMES:
            return
        if scheme == "file":
            if not self.is_file_allowed(url.toLocalFile()):
                info.block(True)
            return
        if scheme in _REMOTE_SCHEMES and not self._config.block_remote_content:
            return
        info.block(True)


def apply_hardened_settings(settings: QWebEngineSettings, security_config,
                            presentation_mode: bool = False) -> None:
    """Configure QWebEngineSettings for the PDF.js viewer page.

    Only what PDF.js needs stays enabled: JavaScript (the viewer is written in
    JavaScript), local file access (the PDF is read via file:// - limited by
    PDFRequestInterceptor), writing to the clipboard ("copy all") and canvas
    readback. Everything else is switched off; scripts cannot read the clipboard.
    Attributes unknown to the installed Qt version are skipped.
    """
    A = QWebEngineSettings.WebAttribute

    def setattr_safe(name: str, value: bool) -> None:
        attr = getattr(A, name, None)
        if attr is not None:
            settings.setAttribute(attr, value)

    # Needed by PDF.js
    # Clipboard *writing*: PDF.js "copy all" (Ctrl+A, Ctrl+C) uses
    # navigator.clipboard.writeText(). Reading stays impossible:
    # JavascriptCanPaste is off and permission requests are denied.
    setattr_safe("JavascriptCanAccessClipboard", True)
    setattr_safe("JavascriptEnabled", True)
    setattr_safe("LocalContentCanAccessFileUrls", True)
    setattr_safe("AutoLoadImages", True)
    # Remote access from file:// pages only if remote content is wanted
    setattr_safe("LocalContentCanAccessRemoteUrls", not security_config.block_remote_content)
    # Presentation mode needs the Fullscreen API
    setattr_safe("FullScreenSupportEnabled", bool(presentation_mode))

    # Not needed - switched off
    for name in (
        "PluginsEnabled",
        "PdfViewerEnabled",              # Chromium's own PDF viewer
        "JavascriptCanOpenWindows",
        "JavascriptCanPaste",            # no clipboard reading by scripts
        "AllowWindowActivationFromJavaScript",
        "LocalStorageEnabled",
        "WebGLEnabled",
        "Accelerated2dCanvasEnabled",
        "ScreenCaptureEnabled",
        "AllowRunningInsecureContent",
        "AllowGeolocationOnInsecureOrigins",
        "HyperlinkAuditingEnabled",
        "DnsPrefetchEnabled",
        "NavigateOnDropEnabled",
        "ErrorPageEnabled",
        "AutoLoadIconsForPage",
    ):
        setattr_safe(name, False)
    setattr_safe("WebRTCPublicInterfacesOnly", True)
    setattr_safe("PlaybackRequiresUserGesture", True)


def deny_all_permissions(page: QWebEnginePage) -> None:
    """Deny every permission request (camera, microphone, geolocation, ...)."""
    # Qt >= 6.8
    if hasattr(page, "permissionRequested"):
        def _deny(permission):
            try:
                permission.deny()
            except Exception:
                pass
        page.permissionRequested.connect(_deny)
    # Older Qt versions
    elif hasattr(page, "featurePermissionRequested"):
        def _deny_feature(origin, feature):
            try:
                page.setFeaturePermission(
                    origin, feature,
                    QWebEnginePage.PermissionPolicy.PermissionDeniedByUser)
            except Exception:
                pass
        page.featurePermissionRequested.connect(_deny_feature)


class PDFWebEnginePage(QWebEnginePage):
    """Custom QWebEnginePage with security controls and link handling."""

    def __init__(
        self,
        profile: QWebEngineProfile,
        security_config: PDFSecurityConfig,
        parent=None
    ):
        """Initialize secure web engine page.

        Args:
            profile: QWebEngineProfile with security settings.
            security_config: Security configuration.
            parent: Parent widget.
        """
        super().__init__(profile, parent)
        self.security_config = security_config
        self._parent_widget = parent
        # Set by the backend: returns True for the bundled PDF.js viewer URL.
        self.is_viewer_url: Optional[Callable[[QUrl], bool]] = None
        # Set by the backend: called with the URL of a blocked navigation.
        self.on_navigation_blocked: Optional[Callable[[QUrl], None]] = None
        deny_all_permissions(self)

    def javaScriptConfirm(self, securityOrigin: QUrl, msg: str) -> bool:
        """Intercept JavaScript confirm dialogs including beforeunload.

        The beforeunload event in browsers triggers a confirm dialog asking
        "Are you sure you want to leave this page?". By always returning True,
        we suppress this dialog completely. Qt handles unsaved changes through
        its own mechanism (AnnotationStateTracker + handle_unsaved_changes).

        This is the definitive way to prevent PDF.js's beforeunload dialog
        from appearing, regardless of how PDF.js registers its handler.

        Args:
            securityOrigin: Origin of the script requesting confirmation.
            msg: The confirmation message (ignored).

        Returns:
            True always - allows navigation without showing browser dialog.
        """
        # Always allow navigation - Qt handles unsaved changes separately
        # through AnnotationStateTracker and handle_unsaved_changes()
        return True

    def acceptNavigationRequest(
        self,
        url: QUrl,
        nav_type: QWebEnginePage.NavigationType,
        is_main_frame: bool
    ) -> bool:
        """Control navigation requests based on security policy.

        Args:
            url: Target URL.
            nav_type: Type of navigation.
            is_main_frame: Whether this is the main frame.

        Returns:
            True if navigation is allowed, False otherwise.
        """
        scheme = url.scheme().lower()

        if self.security_config.allow_foreign_pages:
            # Legacy behaviour (< 1.5.0) - see warning in PDFSecurityConfig
            if scheme in ("file", "data", "blob"):
                return True
        else:
            if scheme == "about":
                return True
            if is_main_frame:
                # The main frame may only show the bundled PDF.js viewer.
                if scheme == "file" and self.is_viewer_url is not None \
                        and self.is_viewer_url(url):
                    return True
            elif scheme in ("data", "blob"):
                # Sub frames created by PDF.js itself
                return True
            elif scheme == "file" and self.is_viewer_url is not None \
                    and self.is_viewer_url(url):
                return True
            is_link = nav_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked
            if not (is_link and scheme in self.security_config.allowed_protocols):
                # Everything except a clicked external link is blocked; a
                # clicked link is handled below and never opens in place.
                if self.on_navigation_blocked is not None:
                    self.on_navigation_blocked(url)
                return False

        # Handle allowed protocol links
        if scheme in self.security_config.allowed_protocols:
            if not self.security_config.allow_external_links:
                # Block and emit signal
                if self._parent_widget and hasattr(
                    self._parent_widget, 'external_link_blocked'
                ):
                    self._parent_widget.external_link_blocked.emit(url.toString())
                return False

            # Open in external browser instead of navigating
            if nav_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
                if self.security_config.confirm_before_external_link:
                    # Show confirmation dialog with translated buttons
                    translations = get_translations()
                    title = translations['open_link_title']
                    message = translations['open_link_message'].format(url=url.toString())
                    dialog = QMessageBox(self._parent_widget)
                    dialog.setWindowTitle(title)
                    dialog.setText(message)
                    dialog.setIcon(QMessageBox.Icon.Question)
                    open_btn = dialog.addButton(
                        translations['button_open'], QMessageBox.ButtonRole.AcceptRole)
                    dialog.addButton(
                        translations['button_cancel'], QMessageBox.ButtonRole.RejectRole)
                    dialog.setDefaultButton(open_btn)
                    dialog.exec()
                    if dialog.clickedButton() == open_btn:
                        _open_url_safely(url, self.security_config.open_url_handler)
                else:
                    _open_url_safely(url, self.security_config.open_url_handler)
                return False

            # Allow loading remote content if configured
            return not self.security_config.block_remote_content

        # Block all other schemes
        return False

    def javaScriptConsoleMessage(
        self,
        level: QWebEnginePage.JavaScriptConsoleMessageLevel,
        message: str,
        line_number: int,
        source_id: str
    ):
        """Log JavaScript console messages for debugging.

        Args:
            level: Message level (Info, Warning, Error).
            message: Console message.
            line_number: Line number in source.
            source_id: Source file ID.
        """
        level_str = {
            QWebEnginePage.JavaScriptConsoleMessageLevel.InfoMessageLevel: "INFO",
            QWebEnginePage.JavaScriptConsoleMessageLevel.WarningMessageLevel: "WARNING",
            QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel: "ERROR",
        }.get(level, "LOG")

        # Optionally log to console (can be disabled in production)
        # print(f"[JS {level_str}] {source_id}:{line_number} - {message}")


class PDFSecurityManager:
    """Manages security settings for QWebEngineView.

    Configures QWebEngineProfile, settings, and creates secure pages.
    """

    def __init__(self, security_config: Optional[PDFSecurityConfig] = None):
        """Initialize security manager.

        Args:
            security_config: Security configuration. If None, uses defaults.
        """
        self.config = security_config or PDFSecurityConfig()
        self.profile: Optional[QWebEngineProfile] = None
        self.interceptor: Optional[PDFRequestInterceptor] = None

    def configure_profile(self) -> QWebEngineProfile:
        """Create and configure QWebEngineProfile with security settings.

        Returns:
            Configured QWebEngineProfile instance.
        """
        # Create isolated profile (not shared)
        profile = QWebEngineProfile()

        # Disable HTTP cache for security
        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)

        # Disable persistent storage
        profile.setPersistentStoragePath("")

        # Only what PDF.js needs; everything else switched off
        apply_hardened_settings(profile.settings(), self.config)

        # Block remote requests and restrict local file access
        self.interceptor = PDFRequestInterceptor(self.config, parent=profile)
        profile.setUrlRequestInterceptor(self.interceptor)

        self.profile = profile
        return profile

    def create_page(self, profile=None, parent=None) -> PDFWebEnginePage:
        """Create a secure QWebEnginePage instance.

        Args:
            profile: Optional QWebEngineProfile to use (for profile isolation).
                    If None, uses the manager's configured profile.
            parent: Parent widget.

        Returns:
            Configured PDFWebEnginePage instance.
        """
        if profile is None:
            if self.profile is None:
                self.configure_profile()
            profile = self.profile

        return PDFWebEnginePage(profile, self.config, parent)

    def validate_url(self, url: QUrl) -> bool:
        """Validate URL against security policy.

        Args:
            url: URL to validate.

        Returns:
            True if URL is allowed, False otherwise.
        """
        scheme = url.scheme().lower()

        # Local files: subject to restrict_file_access
        if scheme == "file":
            if self.interceptor is not None:
                return self.interceptor.is_file_allowed(url.toLocalFile())
            return not self.config.restrict_file_access

        # Allow data and blob URLs
        if scheme in ["data", "blob"]:
            return True

        # Check remote content
        if scheme in ["http", "https"]:
            if self.config.block_remote_content:
                return False
            return True

        # Check custom protocols
        if scheme in self.config.allowed_protocols:
            return True

        return False
