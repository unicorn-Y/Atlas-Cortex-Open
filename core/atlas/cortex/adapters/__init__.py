from .antigravity import collect_antigravity
from .codex import collect_codex
from .zcode import collect_zcode
from .hermes import collect_hermes
from .dsh import collect_dsh
from .powershell import collect_powershell

ADAPTERS = {
    "antigravity": collect_antigravity,
    "codex": collect_codex,
    "zcode": collect_zcode,
    "hermes": collect_hermes,
    "dsh": collect_dsh,
    "powershell": collect_powershell,
}
