# 上流2D→3D姿勢推定 精製レポート

## 概要

`positions_final.npz`（SHA-256 `d16a8e450bdf614d85309c7d1be3384874829ceb1cc6fb9da72fa5698468fe10`）を、GPU再推論なしのCPU最適化で精製した。実装は `src/video_motion_extraction/pose_refinement.py`、オフライン再現コマンドは `scripts/refine_upstream_pose.py`、比較動画生成は `scripts/render_upstream_pose_comparison.py` にある。

本精製は特定フレームの決め打ちや手動ポーズ差替えを含まない。全283フレームに共通する次の統計的制約だけを使う。

- 信頼度加重2D再投影整合（弱透視カメラ、全フレーム共通）
- 投影長の90パーセンタイルと上流骨長から推定する時間一定骨長
- Hip相対の部位別絶対深度低減（単眼深度幻視の抑制）
- 上流推定からの変位・速度・加速度・接地ペナルティ

## 定量結果

### 代表姿勢

「投影脊柱角」は推定カメラ画像平面上の角度で、負値は画面左方向への前傾を意味する。f100では元映像の実前傾を保持することが目的であり、0°へ潰さないことが確認できる。

| 指標 | 2D観測 | 改善前3D | 改善後3D | 判定 |
|---|---:|---:|---:|---|
| f100 投影脊柱角 | -35.5° | -17.9° | -35.5° | 実前傾を保持・復元 |
| f150 投影脊柱角 | -11.6° | +5.9° | -11.6° | 直立局面の誤差を低減 |
| f150 legacy脊柱前傾 | — | +28.3° | -2.0° | +28°の過前傾を解消 |
| f210 右膝角（3D） | 90〜110°級 | 144.4° | 110.9° | 膝上げへ大きく接近 |
| f210 右膝角（投影） | 104.1° | 169.6° | 104.1° | 元映像と一致 |

legacy脊柱前傾は、従来検証と同じく上流初期推定のNose→Thorax水平成分から前方軸を推定する指標である。この軸自体が単眼深度幻視を含むため、深度補正後の絶対値ではなく、カメラ画像平面の投影脊柱角を主判定に使った。

### 全283フレーム品質

| 指標 | 改善前 | 改善後 |
|---|---:|---:|
| 2D再投影 weighted RMS | 59.31 px | 0.101 px |
| 2D再投影 weighted mean | 49.37 px | 0.067 px |
| 2D再投影 p90 | 97.80 px | 0.133 px |
| 骨長変動係数 平均 | 0.157 | 0.089 |
| 骨長変動係数 最大 | 0.272 | 0.171 |
| 関節ステップ平均 | 0.0175 m/frame | 0.0233 m/frame |
| 関節ステップ最大 | 0.115 m/frame | 0.173 m/frame |
| 関節加速度平均 | 0.00477 | 0.00430 |
| 関節加速度最大 | 0.0499 | 0.0936 |

再投影誤差は最適化で使用した弱透視モデル上のモデル内指標であり、独立した外部計測ではない。骨長は平均・最大とも改善した。加速度平均は改善し、ステップ増分は主に手首の高速スイング（f102–f104, f156–f158）を2D観測へ合わせた結果である。一方、RFoot付近（f199）の深度自由度に由来する加速度ピークが残る。

## 成果物

| ファイル | SHA-256 |
|---|---|
| `positions_final_baseline.npz` | `d16a8e450bdf614d85309c7d1be3384874829ceb1cc6fb9da72fa5698468fe10` |
| `keypoints_2d_processed.npz` | `66a3085aff9144bbabec7d8f25b3e104cd82e8e09f9a73e598c3125904a31fc2` |
| `positions_final_refined.npz` | `b20afe875437dafd3b34c685c205716a3e8e62db7187f0fde2778bf4ca7f5579` |
| `upstream_pose_before_after.mp4` | `8dacddfcdad862979b6e91d333485744370525f9239177a83777fe2bb40ac296` |
| `comparison_f100.png` | `7dda3bc2141112407257c1f0e168ec3021152708f44a6ec9cf63e57501075345` |
| `comparison_f150.png` | `d1359ab9986bbe7eb6c4ddd3ec5d73316989a2a5f9bf076ca3d3913d9d659cf2` |
| `comparison_f210.png` | `5cac45fd5c3bf03ce52a1fbb7424a3c3534031e62286262b25f34803109d7866` |
| `refinement_metrics.json` | `4420ce49eb69e44e980d36429d9220d2f329acae401808435af375d0d41e6504` |

MP4はH.264 / `yuv420p` / 25fps / 283フレーム / 1920x360で、`moov` atomが`mdat`より先にあるfaststart配置を確認した。代表PNGはこのMP4からffmpegで直接抽出した。

## 再現コマンド

```bash
PYTHONPATH=src python scripts/refine_upstream_pose.py \
  --positions data/benchmark/upstream_pose_refinement/positions_final_baseline.npz \
  --keypoints data/benchmark/upstream_pose_refinement/keypoints_2d_processed.npz \
  --output data/benchmark/upstream_pose_refinement/positions_final_refined.npz \
  --metrics data/benchmark/upstream_pose_refinement/refinement_metrics.json

PYTHONPATH=src python scripts/render_upstream_pose_comparison.py \
  --video data/input/test_clip.mp4 \
  --before data/benchmark/upstream_pose_refinement/positions_final_baseline.npz \
  --after data/benchmark/upstream_pose_refinement/positions_final_refined.npz \
  --keypoints data/benchmark/upstream_pose_refinement/keypoints_2d_processed.npz \
  --output data/benchmark/upstream_pose_refinement/upstream_pose_before_after.mp4
```

## 検証

- `ruff check src/video_motion_extraction/pose_refinement.py scripts/refine_upstream_pose.py scripts/render_upstream_pose_comparison.py`: PASS
- `pytest tests/ -m "not gpu" --ignore=tests/test_gui_e2e.py -q`: 138 passed
- 目視: f100の前傾スイング、f150のほぼ直立構え、f210の右脚膝上げが、元映像・改善前・改善後の同一時間軸パネルで確認できる

## CPU+既存素材での上限と残差

1. 単眼映像ではカメラ光軸方向の深度は原理的に未観測であり、絶対深度低減は真値計測ではなくモデル事前である。脚の前後動作や体幹の深度回転は残りうる。
2. 弱透視カメラはレンズ歪み・透視短縮・カメラ微動を表さない。本映像は固定カメラなので実用上は有効だが、手持ち・ズーム映像への一般化は未検証である。
3. H36MのSpine/Thorax/HeadはCOCO関節から合成した中間点であり、解剖学的な脊柱そのものではない。肩幅・骨盤幅の個人差も未同定である。
4. 再投影誤差は弱透視モデル内の目的関数値であり、2D検出器の誤差そのものを除去した意味ではない。特にRFootの接地/離地境界では深度符号の曖昧さが残る。
5. タイムシーケンス全体で最適化しているが、高速手首動作は元の過平滑出力より大きな速度を回復する。独立モーションキャプチャがないため、速度絶対値の真値検証はできない。
6. 既存パイプラインのルートモーション視差補正後の世界座標に対して弱透視カメラを当てているため、大きな並進がある映像ではカメラ距離・移動量・深度の分解が一意でない。本検証映像の移動量では姿勢形状への効果が支配的だが、長距離移動を含む入力では別途検証が必要である。
