"""Per-user runtime state (user -> chat -> feature scoping).

Persisted parts are loaded from / saved to the database as one JSON blob.
Global values (original name/photo, warns, locks...) are per-instance, never shared.
"""
from typing import Dict, Set

import logging

LOCK_KEYS = ["links", "stickers", "gifs", "photos", "files", "audio",
             "videos", "forwards", "edittext", "editmedia", "allmedia", "all"]


def _fresh_locks() -> Dict[str, bool]:
    return {k: False for k in LOCK_KEYS}


class UserState:
    def __init__(self, owner_id: int, db, temp_dir):
        self.owner_id = owner_id
        self.db = db
        self.temp_dir = temp_dir

        # --- safe users ---
        self.safe_users: Set[int] = set()
        self.safe_usernames: Dict[str, int] = {}

        # --- auto delete (chat scoped) ---
        self.auto_delete_chats: Dict[int, bool] = {}
        self.delete_target_users: Dict[int, Set[int]] = {}
        self.delete_target_usernames: Dict[int, Set[str]] = {}
        self.delete_delay = 0.02

        # --- reply / swipe / spam (chat or user scoped) ---
        self.swipe_active: Dict[int, str] = {}
        self.swipe_targets: Set[int] = set()          # hotlead: reply-loop targets
        self.replysupreme_targets: Set[int] = set()
        self.spam_active: Dict[int, str] = {}
        self.spam_tokens: Dict[int, object] = {}   # restart-race guards (not persisted)
        self.cspam_tokens: Dict[int, object] = {}  # not persisted
        self.emoloop_tokens: Dict[int, object] = {}  # not persisted
        self.mix_tokens: Dict[int, object] = {}    # not persisted
        self.tagall_tokens: Dict[int, object] = {}   # not persisted
        self.gcname_tokens: Dict[int, object] = {}   # not persisted
        self.gcpfp_tokens: Dict[int, object] = {}    # not persisted
        self.lockname_tokens: Dict[int, object] = {}  # not persisted
        self.lockpfp_tokens: Dict[int, object] = {}   # not persisted
        self.reply_users: Set[int] = set()
        self.rr_users: Set[int] = set()
        self.flag_users: Set[int] = set()
        self.hrr_users: Set[int] = set()
        self.replygod_users: Set[int] = set()
        self.replykeng_users: Dict[int, Dict] = {}
        self.RR_ACTIVE: Dict[int, int] = {}
        self.mimic: Dict[int, int] = {}       # chat_id -> target_user_id (group mode)
        self.mimic_dm: Dict[int, bool] = {}   # chat_id -> active (DM mode, echo everyone)

        # --- reactions ---
        self.react_emoji: Dict[int, str] = {}
        self.react_enabled: Dict[int, bool] = {}
        self.react_targets: Dict[str, str] = {}       # target_uid -> emoji (hotlead)

        # --- nc ---
        self.nc_active: Dict[int, bool] = {}

        # --- profile ---
        self.original_name = None
        self.original_last_name = None
        self.original_bio = None
        self.original_had_photo = False
        self.original_photo_path = None
        self.copied_mode: Dict[int, Dict] = {}

        # --- access ---
        self.access_users: Set[int] = set()

        # --- locks (per-chat; g-prefixed commands use the global layer) ---
        self.locked_features: Dict[int, Dict[str, bool]] = {}
        self.global_locked_features: Dict[str, bool] = _fresh_locks()

        # --- global auto-delete (g-prefixed variants) ---
        self.global_auto_delete = False
        self.global_delete_users: Set[int] = set()
        self.global_delete_usernames: Set[str] = set()

        # --- npm routines / state (advanced raids, gc control) ---
        self.media_pool: Dict[str, list] = {}        # pool name -> [temp file paths]
        self.media_watch: Dict[int, str] = {}        # chat_id -> pool name (watch mode)
        self.mreply_users: Set[int] = set()          # target-mode users
        self.mreply_pool: Dict[int, str] = {}        # user_id -> pool name
        self.mixes: Dict[str, list] = {}             # mix name -> [saved lines]
        self.copy_buffers: Dict[str, str] = {}       # slide|reply|raid -> text
        self.dmlocks: Dict[str, list] = {}           # "chat_user" -> [types]
        self.last_reply_ts: Dict[int, float] = {}    # chat_id -> last auto-reply (not persisted)
        self.stopped_chats: Set[int] = set()         # !stopall runtime gate

        # --- group control / locks ---
        self.gc_names: Dict[int, list] = {}          # chat_id -> [names to rotate]
        self.gcpfp_history: Dict[int, list] = {}     # chat_id -> [photo paths]
        self.lock_gc_name: Dict[int, str] = {}       # chat_id -> locked title
        self.lock_gc_pfp: Dict[int, str] = {}        # chat_id -> locked pfp file path

        # --- misc ---
        self.user_voices: Dict[int, str] = {}
        self.randi_targets: Dict[int, int] = {}
        self.warns: Dict[tuple, int] = {}  # (chat_id, user_id) -> count
        self.watch_target = None
        self.ai_prompt = ""
        self.ai_dm = False
        self.ai_provider = "groq"
        self.ai_keys = {}
        self.ai_model = ""
        self.delays: Dict[str, float] = {"nc": 0.1, "spm": 0.6, "rspm": 0.6, "supremespam": 0.6,
                                         "cspam": 0.4, "emoloop": 0.5, "mix": 0.6, "tagall": 1.0,
                                         "mreply": 1.2, "gcname": 1.0, "gcpfp": 1.0}
        self.user_fonts: Dict[int, int] = {}  # user_id -> font id (0 = default)
        self.auto_fonts: Dict[int, int] = {}  # user_id -> font id (0 = off; !fonton)
        self.saved_bots: list = []
        self.insta_auto = True  # auto IG link -> video conversion (default ON)

        self.load()

    # ---------------- persistence ----------------
    def load(self):
        try:
            data = self.db.get_settings(self.owner_id)
        except Exception:
            data = {}
        self.safe_users = set(data.get("safe_users", []))
        self.safe_usernames = data.get("safe_usernames", {})
        self.auto_delete_chats = {int(k): bool(v) for k, v in data.get("auto_delete_chats", {}).items()}
        dt = data.get("delete_targets", {})
        self.delete_target_users = {int(k): set(v.get("user_ids", [])) for k, v in dt.items()}
        self.delete_target_usernames = {int(k): set(v.get("usernames", [])) for k, v in dt.items()}
        self.react_emoji = {int(k): v for k, v in data.get("react_emoji", {}).items()}
        self.react_enabled = {int(k): bool(v) for k, v in data.get("react_enabled", {}).items()}
        self.react_targets = data.get("react_targets", {})
        self.access_users = set(data.get("access_users", []))
        self.user_voices = {int(k): v for k, v in data.get("user_voices", {}).items()}
        self.user_fonts = {int(k): int(v) for k, v in data.get("user_fonts", {}).items()}
        self.auto_fonts = {int(k): int(v) for k, v in data.get("auto_fonts", {}).items()}
        self.delays.update(data.get("delays", {}))
        self.original_name = data.get("original_name")
        self.original_last_name = data.get("original_last_name")
        self.original_bio = data.get("original_bio")
        self.original_had_photo = bool(data.get("original_had_photo", False))
        self.original_photo_path = data.get("original_photo_path")
        cm = data.get("copied_mode", {})
        self.copied_mode = {int(k): dict(v) for k, v in cm.items()}
        self.saved_bots = data.get("saved_bots", [])
        self.insta_auto = bool(data.get("insta_auto", True))
        # warns: key is "[chat_id]_[user_id]" string in JSON
        self.warns = {}
        for k, v in data.get("warns", {}).items():
            try:
                parts = k.split("_", 1)
                self.warns[(int(parts[0]), int(parts[1]))] = int(v)
            except Exception:
                pass
        self.global_auto_delete = bool(data.get("global_auto_delete", False))
        self.global_delete_users = set(data.get("global_delete_users", []))
        self.global_delete_usernames = set(data.get("global_delete_usernames", []))
        self.reply_users = set(data.get("reply_users", []))
        self.rr_users = set(data.get("rr_users", []))
        self.flag_users = set(data.get("flag_users", []))
        self.hrr_users = set(data.get("hrr_users", []))
        self.replygod_users = set(data.get("replygod_users", []))
        # new keys with fallback to pre-rename keys (replykeng_users / replysupreme_targets)
        self.replykeng_users = {
            int(k): dict(v)
            for k, v in (data.get("replykeng_users")
                         or data.get("replystrom_users", {})).items()}
        self.mimic = {int(k): int(v) for k, v in data.get("mimic", {}).items()}
        self.mimic_dm = {int(k): bool(v) for k, v in data.get("mimic_dm", {}).items()}
        self.swipe_targets = set(data.get("swipe_targets", []))
        self.replysupreme_targets = set(
            data.get("replysupreme_targets")
            or data.get("replybeast_targets", []))
        self.watch_target = data.get("watch_target")
        self.ai_prompt = data.get("ai_prompt", "")
        self.ai_dm = bool(data.get("ai_dm", False))
        self.ai_provider = data.get("ai_provider", "groq")
        self.ai_keys = data.get("ai_keys", {})
        self.ai_model = data.get("ai_model", "")
        self.nc_active = {int(k): bool(v)
                          for k, v in data.get("nc_active", {}).items()}
        self.media_pool = {str(k): list(v)
                           for k, v in data.get("media_pool", {}).items()}
        self.media_watch = {int(k): str(v)
                            for k, v in data.get("media_watch", {}).items()}
        self.mreply_users = set(data.get("mreply_users", []))
        self.mreply_pool = {int(k): str(v)
                            for k, v in data.get("mreply_pool", {}).items()}
        self.mixes = {str(k): list(v)
                      for k, v in data.get("mixes", {}).items()}
        self.copy_buffers = dict(data.get("copy_buffers", {}))
        self.dmlocks = {str(k): list(v)
                        for k, v in data.get("dmlocks", {}).items()}
        self.gc_names = {int(k): list(v)
                         for k, v in data.get("gc_names", {}).items()}
        self.gcpfp_history = {int(k): list(v)
                              for k, v in data.get("gcpfp_history", {}).items()}
        self.lock_gc_name = {int(k): str(v)
                             for k, v in data.get("lock_gc_name", {}).items()}
        self.lock_gc_pfp = {int(k): str(v)
                            for k, v in data.get("lock_gc_pfp", {}).items()}

    def save(self):
        data = {
            "safe_users": list(self.safe_users),
            "safe_usernames": self.safe_usernames,
            "auto_delete_chats": {str(k): v for k, v in self.auto_delete_chats.items()},
            "delete_targets": {
                str(k): {
                    "user_ids": list(self.delete_target_users.get(k, set())),
                    "usernames": list(self.delete_target_usernames.get(k, set())),
                } for k in (set(self.delete_target_users)
                            | set(self.delete_target_usernames))
            },
            "react_emoji": {str(k): v for k, v in self.react_emoji.items()},
            "react_enabled": {str(k): v for k, v in self.react_enabled.items()},
            "react_targets": self.react_targets,
            "access_users": list(self.access_users),
            "user_voices": {str(k): v for k, v in self.user_voices.items()},
            "user_fonts": {str(k): v for k, v in self.user_fonts.items()},
            "auto_fonts": {str(k): v for k, v in self.auto_fonts.items()},
            "delays": self.delays,
            "original_name": self.original_name,
            "original_last_name": self.original_last_name,
            "original_bio": self.original_bio,
            "original_had_photo": self.original_had_photo,
            "original_photo_path": self.original_photo_path,
            "copied_mode": {str(k): v for k, v in self.copied_mode.items()},
            "saved_bots": self.saved_bots,
            "insta_auto": self.insta_auto,
            "global_auto_delete": self.global_auto_delete,
            "global_delete_users": list(self.global_delete_users),
            "global_delete_usernames": list(self.global_delete_usernames),
            "reply_users": list(self.reply_users),
            "rr_users": list(self.rr_users),
            "flag_users": list(self.flag_users),
            "hrr_users": list(self.hrr_users),
            "replygod_users": list(self.replygod_users),
            "replykeng_users": {str(k): v for k, v in self.replykeng_users.items()},
            "mimic": {str(k): v for k, v in self.mimic.items()},
            "mimic_dm": {str(k): v for k, v in self.mimic_dm.items()},
            "swipe_targets": list(self.swipe_targets),
            "replysupreme_targets": list(self.replysupreme_targets),
            "watch_target": self.watch_target,
            "ai_prompt": self.ai_prompt,
            "ai_dm": self.ai_dm,
            "ai_provider": self.ai_provider,
            "ai_keys": self.ai_keys,
            "ai_model": self.ai_model,
            "nc_active": {str(k): v for k, v in self.nc_active.items()},
            "warns": {f"{k[0]}_{k[1]}": v for k, v in self.warns.items()},
            "media_pool": {str(k): list(v) for k, v in self.media_pool.items()},
            "media_watch": {str(k): v for k, v in self.media_watch.items()},
            "mreply_users": list(self.mreply_users),
            "mreply_pool": {str(k): v for k, v in self.mreply_pool.items()},
            "mixes": {str(k): list(v) for k, v in self.mixes.items()},
            "copy_buffers": self.copy_buffers,
            "dmlocks": {str(k): list(v) for k, v in self.dmlocks.items()},
            "gc_names": {str(k): list(v) for k, v in self.gc_names.items()},
            "gcpfp_history": {str(k): list(v) for k, v in self.gcpfp_history.items()},
            "lock_gc_name": {str(k): v for k, v in self.lock_gc_name.items()},
            "lock_gc_pfp": {str(k): v for k, v in self.lock_gc_pfp.items()},
        }
        try:
            self.db.save_settings(self.owner_id, data)
        except Exception as e:
            logging.getLogger("supreme.state").warning(
                "UserState.save failed for owner %s: %s",
                self.owner_id, getattr(e, "message", e))

    # ---------------- helpers ----------------
    def is_safe(self, user_id: int, username: str = None) -> bool:
        if user_id in self.safe_users:
            return True
        if username and username.lower() in self.safe_usernames:
            return True
        return False

    def add_safe(self, user_id: int, username: str = None):
        self.safe_users.add(user_id)
        if username:
            self.safe_usernames[username.lower()] = user_id
        self.save()

    def should_delete(self, chat_id: int, user_id: int, username: str = None) -> bool:
        if user_id in self.global_delete_users:
            return True
        if username and username.lower() in self.global_delete_usernames:
            return True
        if chat_id in self.delete_target_users and user_id in self.delete_target_users[chat_id]:
            return True
        if username and chat_id in self.delete_target_usernames and username.lower() in self.delete_target_usernames[chat_id]:
            return True
        return False

    def add_delete_target(self, chat_id: int, user_id: int, username: str = None):
        self.delete_target_users.setdefault(chat_id, set()).add(user_id)
        if username:
            self.delete_target_usernames.setdefault(chat_id, set()).add(username.lower())
        self.save()

    def remove_delete_target(self, chat_id: int, user_id: int, username: str = None):
        if chat_id in self.delete_target_users:
            self.delete_target_users[chat_id].discard(user_id)
        if username and chat_id in self.delete_target_usernames:
            self.delete_target_usernames[chat_id].discard(username.lower())
        self.save()

    def add_global_delete_target(self, user_id: int, username: str = None):
        self.global_delete_users.add(user_id)
        if username:
            self.global_delete_usernames.add(username.lower())
        self.save()

    def remove_global_delete_target(self, user_id: int, username: str = None):
        self.global_delete_users.discard(user_id)
        if username:
            self.global_delete_usernames.discard(username.lower())
        self.save()

    def has_access(self, user_id: int, owner_id: int) -> bool:
        return user_id == owner_id or user_id in self.access_users

    def give_access(self, user_id: int):
        self.access_users.add(user_id)
        self.save()

    # ---------------- user font ----------------
    def get_font(self, user_id: int) -> int:
        return self.user_fonts.get(user_id, 0)

    def set_font(self, user_id: int, font_id: int):
        font_id = int(font_id or 0)
        if font_id:
            self.user_fonts[user_id] = font_id
        else:
            self.user_fonts.pop(user_id, None)
        self.save()

    # ---------------- auto font (!fonton / !fontoff) ----------------
    def get_autofont(self, user_id: int) -> int:
        return self.auto_fonts.get(user_id, 0)

    def set_autofont(self, user_id: int, font_id: int):
        font_id = int(font_id or 0)
        if font_id:
            self.auto_fonts[user_id] = font_id
        else:
            self.auto_fonts.pop(user_id, None)
        self.save()
