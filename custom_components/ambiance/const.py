"""Constants for ambiance."""

DOMAIN = "ambiance"
# Config entry data: one entry per room.
CONF_KEY = "key"        # the room's key, fixed at creation (unique id, entity unique ids)
CONF_FILE = "file"      # the room's YAML file, relative to the config folder
CONF_LIGHTS = "lights"  # config flow only: the lamps of a new room file
CONF_AREA = "area"      # config flow only: applied to the room's device at its first setup
STORAGE_KEY = "ambiance.modes"
STORAGE_VERSION = 1
SIGNAL_UPDATE = "ambiance_update_{}"
ATTR_AMBIANCE_ROOM = "ambiance_room"  # marks the room lights (not expanded as groups)

MODE_OFF = "off"
MODE_AUTO = "auto"
MODE_MANUAL = "manual"
MODE_PRESET = "preset"
MODE_WAKE = "wake"

DEFAULT_ON_TRANSITION = 2.0
ON_FROM_OFF_TRANSITION = 0.5
STATIC_URL = "/ambiance_static"
CARD_FILE = "ambiance-timeline-card.js"

# Dimmer
DIM_STEP = 0.5          # rungs per press
DIM_TRANSITION = 0.4    # seconds
HOLD_RATE = 0.5         # rungs per second while held
HOLD_TICK = 0.4         # seconds between hold updates
HOLD_MAX_S = 15         # a hold never runs longer (missed release)
NUDGE_LSTAR = 10.0      # perceived brightness per press in manual / preset

# Turning lamps off
OFF_NO_FADE_BRIGHTNESS = 13  # (of 255, ~5 %) at or below: turn off without a fade
OFF_RECHECK_S = 4            # a lamp reporting `on` after our turn_off is checked again
OFF_MAX_RETRIES = 2          # turn_off resends per lamp, until it's sent an `on` target

# Editor preview
PREVIEW_IDLE_S = 120    # a preview with no update for this long ends itself
