"""TradingAgents operator package.

Imports do not load dotenv files, model credentials, or model-provider packages.
"""

import warnings

warnings.filterwarnings(
    "ignore",
    message=r"The default value of `allowed_objects`.*",
    category=PendingDeprecationWarning,
)
