from dataclasses import dataclass, field
from pathlib import Path
import os
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
# Never search parent directories for credentials.
load_dotenv(ROOT / '.env')


def data_directory():
    value = Path(os.getenv('AGENT_DATA_DIR', 'data'))
    return (value if value.is_absolute() else ROOT / value).resolve()


@dataclass
class Settings:
    data_dir: Path = field(default_factory=data_directory)
    provider: str = field(default_factory=lambda: os.getenv('AGENT_PROVIDER', 'demo'))
    model: str = field(default_factory=lambda: os.getenv('GIGACHAT_MODEL', 'GigaChat-3-Ultra'))
    credentials: str = field(default_factory=lambda: os.getenv('GIGACHAT_CREDENTIALS', ''))
    base_url: str = field(default_factory=lambda: os.getenv('GIGACHAT_BASE_URL', 'https://api.giga.chat/v1').rstrip('/'))
    auth_url: str = field(default_factory=lambda: os.getenv('GIGACHAT_AUTH_URL', 'https://ngw.devices.sberbank.ru:9443/api/v2/oauth'))
    scope: str = field(default_factory=lambda: os.getenv('GIGACHAT_SCOPE', 'GIGACHAT_API_PERS'))
    ca_bundle: str | None = field(default_factory=lambda: os.getenv('GIGACHAT_CA_BUNDLE') or None)
    timeout: int = field(default_factory=lambda: int(os.getenv('GIGACHAT_TIMEOUT', '120')))
    retries: int = field(default_factory=lambda: int(os.getenv('GIGACHAT_RETRIES', '2')))
    embeddings: bool = field(default_factory=lambda: os.getenv('AGENT_EMBEDDINGS', 'false').lower() == 'true')
    embedding_model: str = field(default_factory=lambda: os.getenv('GIGACHAT_EMBEDDING_MODEL', 'EmbeddingsGigaR'))
    max_upload_mb: int = field(default_factory=lambda: int(os.getenv('AGENT_MAX_UPLOAD_MB', '2048')))
    ocr: bool = field(default_factory=lambda: os.getenv('AGENT_OCR', 'true').lower() == 'true')
    api_key: str = field(default_factory=lambda: os.getenv('AGENT_API_KEY', ''))
