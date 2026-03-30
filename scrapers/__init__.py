from .rmsothebys import RMSothebys
from .bonhams import Bonhams
from .gooding import Gooding
from .mecum import Mecum
from .broadarrow import BroadArrow
from .bringatrailer import BringATrailer

SCRAPERS = {
    "rmsothebys": RMSothebys,
    "bonhams": Bonhams,
    "gooding": Gooding,
    "mecum": Mecum,
    "broadarrow": BroadArrow,
    "bringatrailer": BringATrailer,
}

SCRAPER_NAMES = {
    "rmsothebys": "RM Sotheby's",
    "bonhams": "Bonhams",
    "gooding": "Gooding & Company",
    "mecum": "Mecum",
    "broadarrow": "Broad Arrow",
    "bringatrailer": "Bring a Trailer",
}
