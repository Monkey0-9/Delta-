"""Train real DELTA-QF research models on a synchronized market panel."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

import numpy as np
from sklearn.linear_model import Ridge
import torch
from torch.utils.data import DataLoader, Dataset

from quant.forecasting.panel_data import FEATURES, load_panel, purged_folds, targets
from quant.forecasting.panel_model import DeltaQF, multitask_loss
from quant.regime.hmm_enhanced import EnhancedHMM, EnhancedHMMParameters
from quant.regime.jump_model import StatisticalJumpModel


def atomic_json(path, obj):
    tmp = path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def atomic_torch(path, obj):
    tmp = path.with_suffix(path.suffix+".tmp")
    torch.save(obj, tmp)
    tmp.replace(path)


def regime_context(panel, train_last, *, seed, end):
    r = panel.returns[:end].mean(axis=1)
    train = r[20:train_last+1]
    if train.std() < 1e-12:
        raise ValueError("Constant market return training sequence")
    z = (r - train.mean()) / train.std()
    hmm = EnhancedHMM(EnhancedHMMParameters(n_states=3, random_state=seed)).fit(z[20:train_last+1])
    hp = hmm.predict_proba(z)
    state = {"market_mean":float(train.mean()),"market_scale":float(train.std()),
             "hmm":{"means":hmm.means_.tolist(),"variances":hmm.vars_.tolist(),
                    "transition":hmm.trans_mat_.tolist(),"initial":hmm.init_dist_.tolist()},
             "jump":None}
    jp = np.zeros_like(hp)
    available = np.zeros((len(z),1))
    try:
        jump = StatisticalJumpModel(n_states=3, penalty=2.0, seed=seed).fit(z[20:train_last+1])
    except ValueError as exc:
        status = f"UNAVAILABLE: {exc}"
    else:
        jp = np.eye(3)[jump.predict(z)]
        available[:] = 1
        status = "FITTED"
        state["jump"]={"mean":jump.mean_.tolist(),"scale":jump.scale_.tolist(),
                       "centroids":jump.centroids_.tolist(),"penalty":jump.penalty}
    return np.concatenate([hp,jp,available], axis=1).astype(np.float32), status, state


class Windows(Dataset):
    def __init__(self, features, regimes, returns, vol, origins, lookback):
        self.x, self.regimes, self.ret, self.vol = features, regimes, returns, vol
        self.origins, self.lookback = origins, lookback

    def __len__(self):
        return len(self.origins)

    def __getitem__(self, idx):
        t = self.origins[idx]
        return (self.x[t-self.lookback+1:t+1].transpose(1,0,2).copy(),
                self.regimes[t], self.ret[t], self.vol[t])


def _pass(model, dataset, *, device, batch_size, seed, optimizer=None, scaler=None):
    train = optimizer is not None
    model.train(train)
    loader = DataLoader(dataset, batch_size=batch_size, shuffle=train,
                        generator=torch.Generator().manual_seed(seed), num_workers=0)
    losses, predictions = [], []
    for x, regime, ret, vol in loader:
        x, regime, ret, vol = (v.to(device) for v in (x,regime,ret,vol))
        if train:
            optimizer.zero_grad(set_to_none=True)
        with torch.set_grad_enabled(train), torch.autocast(device_type=device.type,
                                                   dtype=torch.float16, enabled=device.type=="cuda"):
            out = model(x, regime)
            loss = multitask_loss(out,ret,vol)
        if not torch.isfinite(loss):
            raise ValueError("Nonfinite model loss")
        if train:
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(optimizer)
            scaler.update()
        else:
            predictions.append({k:v.detach().cpu().numpy() for k,v in out.items() if k != "expert_weights"})
        losses.append((float(loss.detach()), len(x)))
    pred = {k:np.concatenate([p[k] for p in predictions], axis=0) for k in predictions[0]} if predictions else {}
    return sum(a*b for a,b in losses)/sum(b for _,b in losses), pred


def _metrics(pred, true):
    if pred.shape != true.shape or not np.isfinite(pred).all() or not np.isfinite(true).all():
        raise ValueError("Invalid predictions")
    mse = float(np.mean((pred-true)**2))
    zero = float(np.mean(true**2))
    return {"samples":int(true.size), "mse":mse,
            "r2_vs_zero_return":1-mse/zero if zero>0 else None,
            "direction_accuracy":float(np.mean(np.sign(pred)==np.sign(true)))}


def run(panel, output, *, horizons=(1,5,20), lookback=64, folds=2, epochs=20,
        width=64, layers=2, batch_size=16, patience=5, seed=7, device="cpu"):
    output = Path(output)
    if (min(epochs, batch_size, patience, folds, width, layers) < 1
            or width%4 or lookback%4 or not horizons or tuple(sorted(set(horizons))) != tuple(horizons)):
        raise ValueError("Invalid training configuration")
    device = torch.device(device)
    if device.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but not available")
    if device.type == "cpu":
        torch.set_num_threads(1)
    output.mkdir(parents=True, exist_ok=True)
    config = dict(horizons=list(horizons), lookback=lookback, folds=folds, epochs=epochs,
                  width=width, layers=layers, batch_size=batch_size, patience=patience, seed=seed, device=str(device))
    root = Path(__file__).resolve().parents[1]
    sources = ("scripts/train_delta_qf.py", "quant/forecasting/panel_data.py",
               "quant/forecasting/panel_model.py", "quant/regime/hmm_enhanced.py",
               "quant/regime/jump_model.py", "finance_model/evaluation/neural_walk_forward.py")
    manifest = {"data_sha256":panel.data_hash, "manifest_sha256":panel.manifest_hash,
                "source_sha256":{s:hashlib.sha256((root/s).read_bytes()).hexdigest() for s in sources},
                "assets":list(panel.assets), "features":list(FEATURES), "first":panel.times[0],
                "last":panel.times[-1], "coverage":panel.metadata, "configuration":config,
                "torch":str(torch.__version__), "device":torch.cuda.get_device_name(device) if device.type=="cuda" else "CPU",
                "execution_eligible":False, "promotion_eligible":False}
    identity = output/"manifest.json"
    if identity.exists() and json.loads(identity.read_text()) != manifest:
        raise ValueError("Resume manifest mismatch; choose a new output directory")
    atomic_json(identity, manifest)
    report = {"status":"RUNNING", "execution_eligible":False, "promotion_eligible":False, "folds":[]}
    atomic_json(output/"report.json", report)
    returns, vol = targets(panel, horizons)
    try:
        for f,(train,val,test) in enumerate(purged_folds(len(panel.times),lookback=lookback,horizons=horizons,folds=folds)):
            fold_dir=output/f"fold_{f:02d}"
            fold_dir.mkdir(exist_ok=True)
            complete=fold_dir/"result.json"
            if complete.exists():
                report["folds"].append(json.loads(complete.read_text()))
                atomic_json(output/"report.json", report)
                continue
            fold_seed=seed+f
            train_last=int(train[-1])
            observed=panel.features[20:train_last+1]
            mu=observed.mean(axis=(0,1))
            sd=np.maximum(observed.std(axis=(0,1)),1e-6)
            scale=np.maximum(returns[train].std(axis=(0,1)),1e-5)
            x=((panel.features-mu)/sd).clip(-20,20).astype(np.float32)
            reg,jump_status,regime_state=regime_context(panel,train_last,seed=fold_seed,end=int(test[-1])+1)
            y=(returns/scale).astype(np.float32)
            v=(vol/(scale/np.sqrt(np.array(horizons)))).astype(np.float32)
            sets=[Windows(x,reg,y,v,o,lookback) for o in (train,val,test)]
            torch.manual_seed(fold_seed)
            model=DeltaQF(len(FEATURES),len(horizons),width=width,layers=layers).to(device)
            optimizer=torch.optim.AdamW(model.parameters(),lr=3e-4,weight_decay=1e-3)
            scaler=torch.amp.GradScaler("cuda",enabled=device.type=="cuda")
            latest=fold_dir/"latest.pt"
            start,best_loss,stale,history,best_state=0,math.inf,0,[],None
            if latest.exists():
                ck=torch.load(latest,map_location="cpu",weights_only=True)
                model.load_state_dict(ck["model"]); optimizer.load_state_dict(ck["optimizer"])
                scaler.load_state_dict(ck["scaler"])
                start,best_loss,stale,history,best_state=(ck[k] for k in ("epoch","best_loss","stale","history","best_state"))
            for epoch in range(start,epochs):
                if stale>=patience:
                    break
                # Deterministic epoch seed for resumed shuffle/dropout.
                torch.manual_seed(fold_seed*100000+epoch)
                tl,_=_pass(model,sets[0],device=device,batch_size=batch_size,seed=fold_seed+epoch,optimizer=optimizer,scaler=scaler)
                vl,_=_pass(model,sets[1],device=device,batch_size=batch_size,seed=fold_seed)
                history.append({"epoch":epoch+1,"train_loss":tl,"validation_loss":vl})
                if vl<best_loss:
                    best_loss,stale=vl,0
                    best_state={k:v.detach().cpu().clone() for k,v in model.state_dict().items()}
                else:
                    stale+=1
                atomic_torch(latest,{"epoch":epoch+1,"model":model.state_dict(),"optimizer":optimizer.state_dict(),
                                    "scaler":scaler.state_dict(),"best_loss":best_loss,"stale":stale,
                                    "history":history,"best_state":best_state})
                print(f"fold={f+1}/{folds} epoch={epoch+1} train={tl:.6f} val={vl:.6f}",flush=True)
            if best_state is None:
                raise RuntimeError("No valid model checkpoint")
            model.load_state_dict(best_state)
            _,pred=_pass(model,sets[2],device=device,batch_size=batch_size,seed=fold_seed)
            truth=returns[test]
            if not all(np.isfinite(p).all() for p in pred.values()):
                raise ValueError("Nonfinite test predictions")
            # Ridge comparator sees the current panel-feature vector per asset.
            ridge=Ridge(alpha=1.0).fit(x[train].reshape(-1,len(FEATURES)),y[train].reshape(-1,len(horizons)))
            rp=ridge.predict(x[test].reshape(-1,len(FEATURES))).reshape(truth.shape)*scale
            metrics={}
            for hi,h in enumerate(horizons):
                p=pred["median"][:,:,hi]*scale[hi]
                lo=pred["lower"][:,:,hi]*scale[hi]; up=pred["upper"][:,:,hi]*scale[hi]
                actual=truth[:,:,hi]
                probability=1/(1+np.exp(-np.clip(pred["direction_logit"][:,:,hi],-80,80)))
                mask=actual!=0
                metrics[str(h)]={"qf":_metrics(p,actual),"ridge":_metrics(rp[:,:,hi],actual),
                                 "zero_return":_metrics(np.zeros_like(actual),actual),
                                 "nominal_90_interval_coverage":float(np.mean((lo<=actual)&(actual<=up))),
                                 "direction_brier":float(np.mean((probability[mask]-(actual[mask]>0))**2)) if mask.any() else None,
                                 "volatility_mae":float(np.mean(np.abs(pred["volatility"][:,:,hi]*scale[hi]/np.sqrt(h)-vol[test,:,hi])))}
            # Save only research artifacts; deployment/inference contract not provided.
            atomic_torch(fold_dir/"best.pt",{"state_dict":best_state,"configuration":config,
                        "assets":list(panel.assets),"feature_mean":torch.tensor(mu),"feature_scale":torch.tensor(sd),
                        "return_scale":torch.tensor(scale),"regime_state":regime_state,
                        "execution_eligible":False})
            result={"fold":f,"parameters":sum(p.numel() for p in model.parameters()),"jump_status":jump_status,
                    "train_origins":len(train),"validation_origins":len(val),"test_origins":len(test),
                    "train_target_end":panel.times[train[-1]+max(horizons)],"validation_start":panel.times[val[0]],
                    "validation_target_end":panel.times[val[-1]+max(horizons)],"test_start":panel.times[test[0]],
                    "test_target_end":panel.times[test[-1]+max(horizons)],
                    "best_validation_loss":best_loss,"history":history,"test_metrics":metrics,
                    "intervals_calibrated":False,"execution_eligible":False}
            atomic_json(complete,result)
            report["folds"].append(result); atomic_json(output/"report.json",report)
        report["status"]="COMPLETED_RESEARCH_ONLY"
    except Exception as exc:
        report["status"]="FAILED";report["error"]=type(exc).__name__+": "+str(exc)
        atomic_json(output/"report.json",report)
        raise
    atomic_json(output/"report.json",report)
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--instrument",action="append")
    p.add_argument("--price-field",choices=("close","adj_close"),default="adj_close")
    p.add_argument("--horizons",type=int,nargs="+",default=[1,5,20])
    for name,default in (("lookback",64),("folds",2),("epochs",20),("width",64),("layers",2),("batch-size",16),("patience",5),("seed",7)):
        p.add_argument("--"+name,type=int,default=default)
    p.add_argument("--device",choices=("cpu","cuda"),default="cuda")
    args=vars(p.parse_args()); dataset=args.pop("dataset"); output=args.pop("output")
    panel=load_panel(dataset,instruments=args.pop("instrument"),price_field=args.pop("price_field"))
    args["horizons"]=tuple(args["horizons"])
    run(panel,output,**args)


if __name__=="__main__":
    main()
