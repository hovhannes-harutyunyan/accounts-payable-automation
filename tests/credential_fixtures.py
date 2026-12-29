"""Historical parser contracts. Callers supply a temporary root and test values."""
from ap_agent.airwallex import ProviderError
from ap_agent.extraction import ExtractionError


def sandbox_credentials(root, values_in):
    keys = ("AIRWALLEX_CLIENT_ID", "AIRWALLEX_API_KEY")
    path = root / "InvoicePaymentAgent" / ".env"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        values = values_in
    except (OSError, UnicodeError):
        raise ProviderError("could not read the local sandbox .env file") from None
    else:
        values = {}
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or key not in keys or key in values:
                raise ProviderError("invalid sandbox .env format; use one entry per credential")
            values[key] = value.strip()
    pair = tuple(values.get(key, "") for key in keys)
    if not all(value and value.isascii() and value.isprintable() for value in pair):
        raise ProviderError("configure both sandbox credentials in the local .env file or process environment")
    return pair


def openai_key(root, values_in):
    key = values_in.get("OPENAI_API_KEY")
    if not key:
        path = root / "InvoicePaymentAgent" / "openai.env"
        try:
            name, _, key = path.read_text(encoding="utf-8-sig").strip().partition("=")
        except (OSError, UnicodeError):
            raise ExtractionError("could not read the private OpenAI credential file") from None
        if name != "OPENAI_API_KEY":
            raise ExtractionError("expected OPENAI_API_KEY in openai.env")
    if not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
        raise ExtractionError("enter the OpenAI API key in the private openai.env file")
    return key


