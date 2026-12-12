from bots.amano_europa_bot import AmanoEuropaBot
from bots.amano_europa_historico_bot import AmanoEuropaHistoricoBot
from bots.amano_japon_bot import AmanoJaponBot
from bots.amano_japon_historico_bot import AmanoJaponHistoricoBot
from bots.redcomercio_cps_bot import RedComercioCPSBot
from bots.redcomercio_davila_bot import RedComercioDavilaBot

BOT_REGISTRY = {
    "amano_europa": AmanoEuropaBot,
    "amano_europa_historico": AmanoEuropaHistoricoBot,
    "amano_japon": AmanoJaponBot,
    "amano_japon_historico": AmanoJaponHistoricoBot,
    "redcomercio_cps": RedComercioCPSBot,
    "redcomercio_davila": RedComercioDavilaBot,
}