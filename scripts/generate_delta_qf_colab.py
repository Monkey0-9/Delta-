"""Generate the bounded T4 research notebook (no credentials embedded)."""
import json
from pathlib import Path


def markdown(source):
    return dict(cell_type="markdown", metadata={}, source=source.splitlines(keepends=True))


def code(source):
    return dict(cell_type="code", metadata={}, source=source.splitlines(keepends=True),
                execution_count=None, outputs=[])


cells=[
markdown("""# DELTA-QF — GPU quantitative research
Select **Runtime → Change runtime type → T4 GPU**. Run in order. This notebook trains the multi-asset quantitative model, not an LLM. The input must be a licensed/permitted dataset and matching manifest. If you choose the Yahoo research download, its retrospective data and modeled timestamps are not proof of PIT quality. No order execution. The notebook keeps epoch and completed-fold checkpoints in Google Drive.
"""),
code("""from google.colab import drive
drive.mount('/content/drive')
from pathlib import Path
import subprocess, sys, json, hashlib
import torch
assert torch.cuda.is_available(), 'Select GPU runtime before running.'
print('GPU:', torch.cuda.get_device_name(0), 'memory GB:', round(torch.cuda.get_device_properties(0).total_memory / 2**30, 2))
ROOT = Path('/content/Delta-QF')
BRANCH = 'research/causal-regime-learning'
if not ROOT.exists():
    subprocess.run(['git','clone','--branch',BRANCH,'--single-branch','https://github.com/Monkey0-9/Delta-.git',str(ROOT)],check=True)
else:
    assert subprocess.check_output(['git','-C',str(ROOT),'branch','--show-current'],text=True).strip() == BRANCH
    subprocess.run(['git','-C',str(ROOT),'pull','--ff-only'],check=True)
assert (ROOT/'scripts/train_delta_qf.py').exists()
subprocess.run([sys.executable,'-m','pip','install','-q','numpy','scipy','scikit-learn','yfinance'],check=True)
print('Repository:',subprocess.check_output(['git','-C',str(ROOT),'rev-parse','HEAD'],text=True).strip())
"""),
markdown("""## Data and training settings
Use your existing market JSONL **and matching .manifest.json** from Google Drive. If neither exists, set ALLOW_RESEARCH_DOWNLOAD=True only if the provider terms permit your usage. The download does not use a token. Change RUN_NAME for any new data, source version, model configuration or experiment. Keep the same name/settings to resume an interrupted epoch sequence. Do not delete checkpoints or repeatedly optimize reported test results.
"""),
code("""DRIVE_ROOT = Path('/content/drive/MyDrive/delta_qf')
DRIVE_ROOT.mkdir(parents=True, exist_ok=True)
DATA = DRIVE_ROOT/'datasets'/'global.jsonl'
OLD_DATA = Path('/content/drive/MyDrive/delta_century_training/yahoo_century_request.jsonl')
if not DATA.exists() and OLD_DATA.is_file() and OLD_DATA.with_suffix('.manifest.json').is_file():
    DATA = OLD_DATA
ALLOW_RESEARCH_DOWNLOAD = False  # explicitly enable only if permitted
if not DATA.exists():
    assert ALLOW_RESEARCH_DOWNLOAD, 'Provide DATA and its manifest, or enable the research download.'
    from datetime import date
    subprocess.run([sys.executable,'-m','scripts.build_global_market_dataset','--us-panel','--start','2010-01-01',
                    '--end',date.today().isoformat(),'--output',str(DATA)],cwd=ROOT,check=True)
MANIFEST=DATA.with_suffix('.manifest.json')
assert MANIFEST.is_file(), 'Missing matching manifest'
metadata=json.loads(MANIFEST.read_text())
assert hashlib.sha256(DATA.read_bytes()).hexdigest()==metadata['dataset_sha256'], 'Data checksum mismatch'
RUN_NAME = 'qf_t4_v0_001'
OUT = DRIVE_ROOT/'runs'/RUN_NAME
# 963,091 parameters at 9 features and 3 horizons; batch 8 to bound memory.
CMD = [sys.executable,'-u','-m','scripts.train_delta_qf','--dataset',str(DATA),'--output',str(OUT),
       '--device','cuda','--lookback','64','--horizons','1','5','20','--folds','2','--epochs','20',
       '--width','128','--layers','3','--batch-size','8','--patience','5','--seed','7']
"""),
code("""# Run the actual GPU training. Checkpoints are persisted every epoch.
subprocess.run(CMD,cwd=ROOT,check=True)
report=json.loads((OUT/'report.json').read_text())
assert report['status']=='COMPLETED_RESEARCH_ONLY'
print(json.dumps(report,indent=2))
print('Artifacts:', OUT)
"""),
markdown("""## Optional independent statistical/neural baseline harness
This runs the previous HMM/JM and five sequence forecasters as a separate experiment. It is NOT part of DELTA-QF training and does not certify the model. Choose a new output path. This can consume substantial GPU time.
"""),
code("""RUN_LEGACY = False
if RUN_LEGACY:
    subprocess.run([sys.executable,'-m','scripts.evaluate_market_models','--dataset',str(DATA),
                    '--output',str(DRIVE_ROOT/'legacy_research_001.json'),'--include-neural',
                    '--device','cuda','--epochs','12','--folds','2'],cwd=ROOT,check=True)
"""),
markdown("""## Optional separate financial-language model
A T4 supports FP16 rather than native BF16 training. DELTA's QLoRA workflow must be checked for the actual resolved precision; do not force BF16 on a T4. The bundled dataset is synthetic/unverified research only. For meaningful financial reasoning, replace it with a licensed grounded task corpus and independent evaluations. This stage is opt-in and not required for the numerical model. If a Hugging Face token is needed, add an HF_TOKEN secret in Colab and grant access; never paste tokens into notebook cells or output.
"""),
code("""RUN_LLM = False
if RUN_LLM:
    import os
    from google.colab import userdata
    # Public base weights may not require a token. Optional secret access only.
    try:
        token=userdata.get('HF_TOKEN')
    except Exception:
        token=None
    if token:
        os.environ['HF_TOKEN']=token
    del token
    try:
        subprocess.run([sys.executable,'-m','pip','install','-q','transformers','datasets','peft','accelerate','bitsandbytes'],check=True)
        from datetime import datetime, timezone
        llm_out=DRIVE_ROOT/'llm'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        subprocess.run([sys.executable,'-m','scripts.train_full_project','--epochs','1','--output',str(llm_out)],cwd=ROOT,check=True)
    finally:
        os.environ.pop('HF_TOKEN',None)
"""),
markdown("""**Interpret the report truthfully:** zero-return and Ridge comparisons, interval coverage and losses are research results; they do not measure cost-adjusted PnL or establish investment skill. No automatic promotion. Colab does not guarantee T4 availability or uninterrupted sessions. Resume with the same dataset, software, hardware/configuration and output directory; choose a new run if the manifest rejects a mismatch.
"""),
]
if __name__=="__main__":
    path=Path("notebooks/delta_qf_t4.ipynb")
    path.write_text(json.dumps({"cells":cells,"metadata":{"accelerator":"GPU",
                     "kernelspec":{"display_name":"Python 3","language":"python","name":"python3"}},
                     "nbformat":4,"nbformat_minor":4},indent=2),encoding="utf-8")
