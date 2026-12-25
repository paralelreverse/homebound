"""Proto-link - back up your Android phone to your Linux PC when you come home."""

APP_ID = "io.github.homebound.Homebound"
APP_NAME = "Proto-link"
VERSION = "1.4.0"
PROTOCOL_VERSION = 1

# Where new versions are published (see updates.py). Keep in step with the phone app's NewVersion.kt.
RELEASES_PAGE = "https://github.com/paralelreverse/homebound/releases"
RELEASES_API = "https://api.github.com/repos/paralelreverse/homebound/releases?per_page=10"

# Shown before first use and accepted by the user. Keep in step with the phone app's AlphaNotice.kt.
ALPHA_TITLE = "Proto-link is in its alpha stage"
ALPHA_TEXT = (
    "This is an early test version. It may have bugs that lose, damage or overwrite your files, "
    "messages or other data. Keep a separate backup of anything you can't afford to lose.",
    "You test and use Proto-link entirely at your own risk. Any liability for what happens while you "
    "use it, including lost data, is strictly yours. The developers are not responsible.",
)
ALPHA_SHORT = "Alpha version: you use it at your own risk"

DEFAULT_PORT = 47800        # HTTPS API (TCP)
DISCOVERY_PORT = 47801      # LAN discovery (UDP broadcast)
ADMIN_PORT = 47802          # optional browser admin page (HTTPS)

# category key -> (human label, folder name on disk)
CATEGORIES = {
    "photos": ("Photos", "Photos"),
    "videos": ("Videos", "Videos"),
    "music": ("Music & audio", "Music"),
    "files": ("Documents & other files", "Files"),
    "messages": ("SMS & MMS", "Messages"),
    "calls": ("Call log", "Call log"),
    "contacts": ("Contacts", "Contacts"),
    "calendar": ("Calendar", "Calendar"),
    "apps": ("Apps", "Apps"),
}

# Categories whose files are generated exports (sms.xml, contacts.vcf, ...).
# Every changed export is kept as a new timestamped snapshot.
SNAPSHOT_CATEGORIES = {"messages", "calls", "contacts", "calendar"}
