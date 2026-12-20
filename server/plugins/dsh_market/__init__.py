"""dsh plugins: tools from packages installed through the admin console's
安装 dsh 插件 page (see app/dsh). Installed packages live under DSH_DIR, not here."""

from app.dsh import bridge


def get_tools() -> list:
    bridge.active = True
    return [bridge.toolkit()]
