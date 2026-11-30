"""Kesa — batch Lightning payouts from your own wallet.

A CSV of recipients and amounts in; each row paid individually over Lightning
from the user's OWN wallet, to any address (custodial or self-custodial); an
annotated results CSV out. Kesa never receives funds: every payment goes straight
from the user's wallet. It does hold the wallet's credential (an API key or an NWC
connection string), which can spend.
"""

# The one place the version is set (pyproject.toml reads it). Bump it for a
# release and tag that commit vX.Y.Z. The app shows it beside the stage.
__version__ = "0.1.0"

# The release stage the app shows top right ("Alpha · v0.1.0"). Alpha while it
# is a work in progress, public or not; change it here only.
__stage__ = "alpha"
