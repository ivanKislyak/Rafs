"""The current edition of the privacy policy (/privacy/).

Bump POLICY_VERSION and POLICY_DATE whenever the text of core/templates/core/privacy.html changes
in substance: sign-up stores the version a user accepted (User.privacy_policy_version).
"""

from datetime import date

POLICY_VERSION = "1.1"
POLICY_DATE = date(2026, 12, 24)
CONTACT_EMAIL = "hello@rafs.app"
