"""The three ways a tool can say no. The retry table in config/agent.yaml decides what each one leads to."""


class Transient(Exception):
    """A tool failed in a way that trying again could fix (a lost connection, a busy service)."""


class Permanent(Exception):
    """A tool failed and trying again changes nothing (a refused address, a missing sign-in)."""


class Refused(Exception):
    """A gate said no. The model is told why and may choose again; nothing is retried."""


def from_status(service, status, text=""):
    """Turns an HTTP answer into Transient or Permanent. 429 and 5xx are worth trying again; the rest is not."""
    why = " ".join(str(text).split())[:200]
    busy = status == 429 or status >= 500 or (status == 403 and "ratelimit" in why.lower().replace(" ", ""))
    return (Transient if busy else Permanent)(f"{service} answered {status}: {why}" if why else f"{service} answered {status}")
