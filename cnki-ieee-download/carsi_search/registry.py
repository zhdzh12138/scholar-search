"""Database adapters and explicitly scoped session domains."""

from urllib.parse import urlsplit

DB_REGISTRY = {

    "ieee": {
        "name": "ieee",
        "label": "IEEE Xplore",
        "home_url": "https://ieeexplore.ieee.org/Xplore/home.jsp",
        "domains": ("ieee.org",),
        "adapter": "carsi_search.databases.ieee:IeeeAdapter",
    },

    "sciencedirect": {
        "name": "sciencedirect",
        "label": "ScienceDirect (Elsevier)",
        "home_url": "https://www.sciencedirect.com/",
        "domains": ("sciencedirect.com", "sciencedirectassets.com", "elsevier.com"),
        "adapter": "carsi_search.databases.sciencedirect:ScienceDirectAdapter",
    },

    "cnki": {
        "name": "cnki",
        "label": "CNKI 知网",
        "home_url": "https://kns.cnki.net/kns8s/search",
        "domains": ("cnki.net", "cnki.com.cn"),
        "adapter": "carsi_search.databases.cnki:CnkiAdapter",
    },
}


def get_db(name: str) -> dict | None:
    return DB_REGISTRY.get(name)


def list_dbs() -> list[str]:
    return list(DB_REGISTRY.keys())


def domain_matches(host: str, domains) -> bool:
    host = host.lower().lstrip(".").rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def session_domains(db: str | None = None) -> tuple[str, ...]:
    if db is not None:
        config = get_db(db)
        if config is None:
            raise ValueError(f"Unknown database: {db}")
        return config["domains"]
    return tuple(domain for config in DB_REGISTRY.values() for domain in config["domains"])


def database_url(db: str, url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443)
            and domain_matches(parsed.hostname or "", session_domains(db))
        )
    except (ValueError, TypeError):
        return False


def _import_adapter(adapter_path: str):
    import importlib
    module_path, class_name = adapter_path.rsplit(":", 1)
    module = importlib.import_module(module_path)
    return getattr(module, class_name)


async def get_adapter(name: str, page):
    db = get_db(name)
    if not db:
        raise ValueError(f"Unknown database: {name}. Available: {list_dbs()}")
    cls = _import_adapter(db["adapter"])
    return cls(page)
