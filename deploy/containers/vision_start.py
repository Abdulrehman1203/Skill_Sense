"""Verify externally delivered artifacts before starting the dedicated worker."""
import os
from pathlib import Path
import hashlib
import json

manifest = json.loads(Path('/app/ai/vision/model_manifest.json').read_text())
for name, spec in manifest.items():
    path = Path(os.environ.get('INTERVIEW_ANALYSIS_MODEL_DIRECTORY', '/models'), name)
    if not path.is_file() or path.stat().st_size != spec['bytes']:
        raise SystemExit('Missing or invalid vision artifact: ' + name)
    with path.open('rb') as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != spec['sha256']:
            raise SystemExit('Vision artifact checksum mismatch: ' + name)
os.execvp('python', ['python', '-m', 'ai_interview_recruitment.vision_worker'])
