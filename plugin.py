from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TypedDict, cast, final

import sublime
from LSP.plugin import (
    ClientConfig,
    LspPlugin,
    LspTextCommand,
    OnPreStartContext,
    PluginStartError,
    Request,
    ServerResponse,
    notification_handler,
    parse_uri,
    text_document_identifier,
)
from LSP.plugin.core.protocol import ResponseError
from LSP.protocol import DocumentUri, TextDocumentIdentifier
from lsp_utils import (
    InstallDirectory,
    PlatformAssets,
    download_and_extract_github_asset,
    select_platform_asset,
)
from typing_extensions import override

SETTINGS_FILENAME = "LSP-clangd.sublime-settings"
CLANGD_SETTING_TO_ARGUMENT = {
    "number-workers": "-j"
}
CLANGD_VERSION = "23.1.0"
"""The clangd release tag. You can find them on https://github.com/clangd/clangd/releases"""
CLANGD_REPOSITORY = "clangd/clangd"
CLANGD_ASSETS: PlatformAssets = {
    "linux": f"clangd-linux-{CLANGD_VERSION}.zip",
    "osx": f"clangd-mac-{CLANGD_VERSION}.zip",
    "windows": f"clangd-windows-{CLANGD_VERSION}.zip",
}
CLANGD_BINARY = "bin/clangd.exe" if sublime.platform() == "windows" else "bin/clangd"


def get_argument_for_setting(key: str) -> str:
    """
    Returns the command argument for a `clangd.*` key.
    """
    return CLANGD_SETTING_TO_ARGUMENT.get(key, "--" + key)


def set_setting_and_save(key: str, value: str) -> None:
    settings = sublime.load_settings(SETTINGS_FILENAME)
    settings.set(key, value)
    return sublime.save_settings(SETTINGS_FILENAME)


def project_lsp_settings(window: sublime.Window | None, config_name: str) -> tuple[dict, dict] | None:
    """Returns the project data and the config overrides within it, if the project defines any."""
    project_data = window.project_data() if window else None
    if not isinstance(project_data, dict):
        return None
    settings = project_data.get("settings")
    lsp_settings = settings.get("LSP") if isinstance(settings, dict) else None
    overrides = lsp_settings.get(config_name) if isinstance(lsp_settings, dict) else None
    return (project_data, overrides) if isinstance(overrides, dict) else None


def get_project_lsp_setting(window: sublime.Window | None, config_name: str, key: str) -> bool:
    project_settings = project_lsp_settings(window, config_name)
    return project_settings is not None and key in project_settings[1]


def set_project_lsp_setting_and_save(window: sublime.Window, config_name: str, key: str, value: str) -> None:
    project_settings = project_lsp_settings(window, config_name)
    if project_settings is None:
        return
    project_data, overrides = project_settings
    overrides[key] = value
    window.set_project_data(project_data)


def download_clangd(path: Path) -> None:
    asset = select_platform_asset(CLANGD_ASSETS)
    download_and_extract_github_asset(CLANGD_REPOSITORY, CLANGD_VERSION, asset, path, executables=[CLANGD_BINARY])


class FileStatus(TypedDict):
    """Parameters of the `textDocument/clangd.fileStatus` notification."""
    uri: DocumentUri
    """The text document's URI."""
    state: str
    """The human-readable state of the file, for example "parsing includes" or "idle"."""


@final
class Clangd(LspPlugin):

    @classmethod
    @override
    def on_pre_start_async(cls, context: OnPreStartContext) -> None:
        config = context.configuration
        if config.root_settings.get("binary") == "custom":
            clangd_base_command = cast('list[str]', config.initialization_options.get("custom_command"))
        else:
            clangd_path = cls.clangd_path(config)
            if clangd_path is None:
                cls.install_clangd(config, context.view.window())
            clangd_path = cls.clangd_path(config)
            if clangd_path is None:
                raise PluginStartError("clangd is currently not installed")
            clangd_base_command = [str(clangd_path)]

        config.command = clangd_base_command

        for key, value in config.initialization_options.get("clangd").items():
            if value is None:
                continue  # Use clangd default

            if isinstance(value, bool):
                value = str(value).lower()

            if isinstance(value, str) or isinstance(value, int):
                config.command.append("{key}={value}".format(key=get_argument_for_setting(key), value=value))
            else:
                raise TypeError(f"[LSP-clangd] Type {type(value)} not supported for setting {key}.")

    @classmethod
    def install_clangd(cls, configuration: ClientConfig, window: sublime.Window | None) -> None:
        # Binary cannot be set to custom because needs_update_or_installation
        # returns False in this case
        if configuration.root_settings.get("binary") == "system":
            in_project = get_project_lsp_setting(window, configuration.name, "binary")
            settings_location = "project settings" if in_project else "LSP-clangd settings"
            answer = sublime.ok_cancel_dialog(
                "clangd was not found in your path. Would you like to auto-install clangd from GitHub?\n\n"
                f"The \"binary\" setting will be changed to \"auto\" in the {settings_location}.",
                ok_title="Install")
            if not answer:
                raise PluginStartError("clangd is currently not installed")
            if window and in_project:
                set_project_lsp_setting_and_save(window, configuration.name, "binary", "auto")
            else:
                set_setting_and_save("binary", "auto")

        # At this point clangd is not installed and
        # binary setting is "github" or "auto" -> perform installation
        cls.managed_install_dir().install(download_clangd)

    @classmethod
    def clangd_path(cls, configuration: ClientConfig) -> Path | None:
        """The command to start clangd without any configuration arguments"""
        binary_setting = configuration.root_settings.get("binary")
        if binary_setting == "system":
            return cls.system_clangd_path(configuration)
        if binary_setting == "github":
            return cls.managed_clangd_path()
        # binary_setting == "auto":
        return cls.system_clangd_path(configuration) or cls.managed_clangd_path()

    @classmethod
    def system_clangd_path(cls, configuration: ClientConfig) -> Path | None:
        system_binary = cast('str', configuration.root_settings.get("system_binary"))
        # Detect if clangd is installed or the command points to a valid binary.
        # Fallback, shutil.which has issues on Windows.
        system_binary_path = Path(shutil.which(system_binary) or system_binary)
        return system_binary_path if system_binary_path.is_file() else None

    @classmethod
    def managed_clangd_path(cls) -> Path | None:
        install_dir = cls.managed_install_dir()
        if not install_dir.is_installed():
            return None
        # Installed already, so this only records that the installation is in use.
        return install_dir.install(download_clangd) / CLANGD_BINARY

    @classmethod
    def managed_install_dir(cls) -> InstallDirectory:
        return InstallDirectory(
            cls.plugin_storage_path,
            "server",
            CLANGD_VERSION,
            # unversioned directories (named "clangd_{version}") used by previous releases
            legacy_dirs=list(cls.plugin_storage_path.glob("clangd_*")),
        )

    def on_server_response_async(self, response: ServerResponse) -> None:
        if response['method'] == "textDocument/hover" and isinstance(response['result'], dict):
            contents = response['result'].get("contents")
            if isinstance(contents, dict) and contents.get("kind") == "markdown":
                content = re.sub("[ ]{2,}\n-", "\n\n-", contents["value"])
                contents["value"] = content

    @notification_handler("textDocument/clangd.fileStatus")
    def on_file_status(self, params: FileStatus) -> None:
        if (session := self.weaksession()) and (sb := session.get_session_buffer_for_uri_async(params["uri"])):
            state = "" if params["state"] == "idle" else params["state"]
            for session_view in sb.session_views:
                session.config.set_view_status(session_view.view, state)


@final
class LspClangdSwitchSourceHeader(LspTextCommand):

    @override
    def run(self, edit: sublime.Edit) -> None:
        if session := self.session_by_name(self.session_name):
            request: Request[TextDocumentIdentifier, str] = Request("textDocument/switchSourceHeader",
                                                                    text_document_identifier(self.view))
            session.send_request(request, self.on_response_async, self.on_error_async)

    def on_response_async(self, response: str):
        if not response:
            sublime.status_message(f"{self.session_name}: could not determine source/header")
            return
        # session.open_uri_async(response) does currently not focus the view
        _, file_path = parse_uri(response)
        if window := self.view.window():
            window.open_file(file_path)

    def on_error_async(self, error: ResponseError):
        sublime.status_message(f"{self.session_name}: could not switch to source/header: {error}")


def plugin_loaded() -> None:
    Clangd.register()


def plugin_unloaded() -> None:
    Clangd.unregister()
