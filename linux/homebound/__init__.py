"""Homebound - back up your Android phone to your Linux PC when you come home."""

APP_ID = "io.github.homebound.Homebound"
APP_NAME = "Homebound"
VERSION = "1.1.0"
PROTOCOL_VERSION = 1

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
