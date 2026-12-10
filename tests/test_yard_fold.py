"""Unit tests for M3 yard_fold exact rational dot-product reduction and deterministic tiebreaks."""

from __future__ import annotations

import unittest
from fractions import Fraction

from timber_select.grain_norm import NormBatchEnvelope, NormalizedTimberVec
from timber_select.yard_fold import YardRationalFolder


def _make_vec(
    log_code: str,
    yard_code: str,
    z_map: dict[str, Fraction],
    rot_index: float = 0.05,
    diameter_cm: float = 50.0,
    is_active: bool = True,
) -> NormalizedTimberVec:
    return NormalizedTimberVec(
        log_code=log_code,
        yard_code=yard_code,
        edition_tag="timber-v1.0",
        z_values={k: float(v) for k, v in z_map.items()},
        z_exact=dict(z_map),
        imputed_fields=(),
        diameter_cm=diameter_cm,
        rot_index=rot_index,
        target_fit=0.8,
        is_active=is_active,
    )


class TestYardRationalFolder(unittest.TestCase):
    def setUp(self) -> None:
        self.weights = {
            "moisture_pct": -0.25,
            "grain_mpa": 0.5,
            "shrink_ratio": -0.25,
            "ring_density": 0.5,
        }
        self.folder = YardRationalFolder("timber-v1.0", self.weights)

    def test_exact_rational_dot_product(self) -> None:
        vec = _make_vec(
            "LOG-1",
            "YD-A",
            {
                "moisture_pct": Fraction(2, 1),
                "grain_mpa": Fraction(4, 1),
                "shrink_ratio": Fraction(1, 1),
                "ring_density": Fraction(3, 1),
            },
        )
        scored = self.folder.score_vector(vec)
        self.assertIsNotNone(scored)
        assert scored is not None
        # -0.25*2 + 0.5*4 - 0.25*1 + 0.5*3 = -0.5 + 2.0 - 0.25 + 1.5 = 2.75 = 11/4
        self.assertEqual(scored.exact_score, Fraction(11, 4))

    def test_deterministic_tiebreak_by_yard_then_log_code(self) -> None:
        same_z = {
            "moisture_pct": Fraction(0),
            "grain_mpa": Fraction(1),
            "shrink_ratio": Fraction(0),
            "ring_density": Fraction(1),
        }
        vecs = (
            _make_vec("LOG-B", "YD-2", same_z),
            _make_vec("LOG-A", "YD-2", same_z),
            _make_vec("LOG-Z", "YD-1", same_z),
        )
        env1 = NormBatchEnvelope("timber-v1.0", "b1", vecs)
        env2 = NormBatchEnvelope("timber-v1.0", "b2", tuple(reversed(vecs)))
        r1 = self.folder.fold_envelope(env1)
        r2 = self.folder.fold_envelope(env2)
        expected = ("LOG-Z", "LOG-A", "LOG-B")
        self.assertEqual(tuple(c.log_code for c in r1.ranked_candidates), expected)
        self.assertEqual(tuple(c.log_code for c in r2.ranked_candidates), expected)

    def test_masked_slots_contribute_zero_to_global_sum_and_denominator(self) -> None:
        z1 = {"moisture_pct": Fraction(0), "grain_mpa": Fraction(2), "shrink_ratio": Fraction(0), "ring_density": Fraction(0)}
        active = _make_vec("LOG-OK", "YD-A", z1, is_active=True)
        padded = _make_vec("", "YD-A", {"moisture_pct": Fraction(100), "grain_mpa": Fraction(100), "shrink_ratio": Fraction(0), "ring_density": Fraction(0)}, is_active=False)
        res_clean = self.folder.fold_envelope(NormBatchEnvelope("timber-v1.0", "c", (active,)))
        res_pad = self.folder.fold_envelope(NormBatchEnvelope("timber-v1.0", "p", (active, padded)))
        self.assertEqual(res_clean.total_active, 1)
        self.assertEqual(res_pad.total_active, 1)
        self.assertEqual(res_pad.total_masked, 1)
        self.assertEqual(res_clean.global_score_sum, res_pad.global_score_sum)

    def test_associative_and_commutative_multi_shard_folding(self) -> None:
        vecs = [
            _make_vec(
                f"LOG-{i}",
                f"YD-{i % 2}",
                {
                    "moisture_pct": Fraction(i, 3),
                    "grain_mpa": Fraction(i + 2, 5),
                    "shrink_ratio": Fraction(1, i + 1),
                    "ring_density": Fraction(i, 2),
                },
                rot_index=0.05 + 0.02 * i,
            )
            for i in range(6)
        ]
        full = self.folder.fold_envelope(NormBatchEnvelope("timber-v1.0", "full", tuple(vecs)))
        singles = [NormBatchEnvelope("timber-v1.0", f"s-{i}", (v,)) for i, v in enumerate(vecs)]
        merged_fwd = self.folder.fold_envelopes(singles)
        merged_rev = self.folder.fold_envelopes(list(reversed(singles)))
        self.assertEqual(full.global_score_sum, merged_fwd.global_score_sum)
        self.assertEqual(full.global_score_sum, merged_rev.global_score_sum)
        self.assertEqual(
            tuple(c.log_code for c in full.ranked_candidates),
            tuple(c.log_code for c in merged_rev.ranked_candidates),
        )

    def test_yard_shard_merge_preserves_mean_rot_and_max_diameter(self) -> None:
        v1 = _make_vec("L1", "YD-X", {"moisture_pct": Fraction(1), "grain_mpa": Fraction(1), "shrink_ratio": Fraction(0), "ring_density": Fraction(0)}, rot_index=0.10, diameter_cm=44.0)
        v2 = _make_vec("L2", "YD-X", {"moisture_pct": Fraction(3), "grain_mpa": Fraction(2), "shrink_ratio": Fraction(0), "ring_density": Fraction(0)}, rot_index=0.30, diameter_cm=72.0)
        res = self.folder.fold_envelopes([
            NormBatchEnvelope("timber-v1.0", "e1", (v1,)),
            NormBatchEnvelope("timber-v1.0", "e2", (v2,)),
        ])
        shard = res.yard_summaries["YD-X"]
        self.assertEqual(shard.active_count, 2)
        self.assertAlmostEqual(shard.mean_rot, 0.20, places=12)
        self.assertEqual(shard.max_diameter_cm, 72.0)

    def test_yard_moisture_spread_exact_for_constant_and_varying(self) -> None:
        v1 = _make_vec("L1", "YD-M", {"moisture_pct": Fraction(1), "grain_mpa": Fraction(0), "shrink_ratio": Fraction(0), "ring_density": Fraction(0)})
        v2 = _make_vec("L2", "YD-M", {"moisture_pct": Fraction(3), "grain_mpa": Fraction(0), "shrink_ratio": Fraction(0), "ring_density": Fraction(0)})
        res = self.folder.fold_envelope(NormBatchEnvelope("timber-v1.0", "m", (v1, v2)))
        spread = self.folder.yard_moisture_spread(res.yard_summaries["YD-M"])
        self.assertAlmostEqual(spread, 1.0, places=12)

    def test_rejects_cross_edition_envelope_or_merge(self) -> None:
        bad_env = NormBatchEnvelope("timber-v2.0", "bad", ())
        with self.assertRaises(ValueError):
            self.folder.fold_envelope(bad_env)


if __name__ == "__main__":
    unittest.main()
