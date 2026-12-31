"""Model training and causality tests on explicitly synthetic fixtures."""
import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path

import numpy as np

try:
    import torch
except ImportError:
    torch = None

from quant.forecasting.panel_data import panel_from_arrays, purged_folds, targets


def fixture(n=210, modified=False):
    rng=np.random.default_rng(5)
    r=rng.normal(0,.01,(n,3))
    r[:,1]+=r[:,0]*.3
    p=100*np.exp(np.cumsum(r,axis=0))
    if modified:
        p[150:]*=2
    times=[(datetime(2020,1,1,tzinfo=timezone.utc)+timedelta(days=i)).isoformat() for i in range(n)]
    return panel_from_arrays(times,["A","B","C"],p,np.full_like(p,100),p*1.01,p*.99,
                             data_hash="synthetic-fixture",manifest_hash="synthetic",
                             metadata={"synthetic":True,"execution_eligible":False})


class PanelTests(unittest.TestCase):
    def test_features_prefix_and_targets(self):
        a,b=fixture(),fixture(modified=True)
        np.testing.assert_array_equal(a.features[:150],b.features[:150])
        r,v=targets(a,(1,5))
        np.testing.assert_allclose(r[0,:,1],np.log(a.prices[5]/a.prices[0]))
        np.testing.assert_allclose(v[0,:,1],np.sqrt(np.mean(a.returns[1:6]**2,axis=0)))
        self.assertTrue(np.isnan(r[-5:,:,1]).all())

    def test_purge(self):
        for tr,va,te in purged_folds(210,lookback=16,horizons=(1,5),folds=2):
            self.assertLess(tr[-1]+5, va[0]);self.assertLess(va[-1]+5,te[0])


@unittest.skipIf(torch is None,"PyTorch unavailable")
class NeuralTests(unittest.TestCase):
    def test_real_gradients_and_monotone_quantiles(self):
        from quant.forecasting.panel_model import DeltaQF,multitask_loss
        torch.set_num_threads(1)
        torch.manual_seed(1)
        m=DeltaQF(9,2,width=16,layers=1,dropout=0)
        x=torch.randn(2,3,16,9);z=torch.randn(2,7);y=torch.randn(2,3,2);v=y.abs()
        a=m(x,z)
        self.assertTrue(torch.all(a["lower"]<=a["median"]))
        self.assertTrue(torch.all(a["median"]<=a["upper"]))
        before=m.input.weight.detach().clone()
        opt=torch.optim.AdamW(m.parameters())
        loss=multitask_loss(a,y,v);loss.backward();opt.step()
        self.assertFalse(torch.equal(before,m.input.weight))
        m.eval()
        with torch.no_grad():
            a=m(x,z)["median"];b=m(x[:1],z[:1])["median"]
        torch.testing.assert_close(a[:1],b,rtol=1e-5,atol=1e-6)

    def test_actual_training_and_resume(self):
        from scripts.train_delta_qf import run
        with tempfile.TemporaryDirectory() as tmp:
            config=dict(horizons=(1,5),lookback=16,folds=1,epochs=2,width=16,layers=1,batch_size=16)
            a=run(fixture(),Path(tmp),**config)
            self.assertEqual(a["status"],"COMPLETED_RESEARCH_ONLY")
            self.assertEqual(len(a["folds"][0]["history"]),2)
            self.assertTrue((Path(tmp)/"fold_00/best.pt").is_file())
            state=torch.load(Path(tmp)/"fold_00/best.pt",weights_only=True)
            self.assertFalse(state["execution_eligible"])
            self.assertIn("regime_state",state)
            b=run(fixture(),Path(tmp),**config)
            self.assertEqual(a,b)
            with self.assertRaises(ValueError):
                run(fixture(),Path(tmp),**{**config,"epochs":3})


if __name__=="__main__":
    unittest.main()
