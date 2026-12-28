# 上流2D→3D姿勢推定 精製レポート

## 概要

`positions_final.npz`（SHA-256 `d16a8e450bdf614d85309c7d1be3384874829ceb1cc6fb9da72fa5698468fe10`）を、GPU再推論なしのCPU最適化で精製した。実装は `src/video_motion_extraction/pose_refinement.py`、オフライン再現コマンドは `scripts/refine_upstream_pose.py`、比較動画生成は `scripts/render_upstream_pose_comparison.py` にある。

本精製は特定フレームの決め打ちや手動ポーズ差替えを含まない。全283フレームに共通する次の統計的制約だけを使う。

- 信頼度加重2D再投影整合（等方・直交制約付き弱透視カメラ、全フレーム共通）
- 投影長の90パーセンタイルと上流骨長から推定する時間一定骨長
- Hip相対の部位別絶対深度低減（単眼深度幻視の抑制）
- 上流推定からの変位・速度・加速度・接地ペナルティ

## フレーム基準

- 本レポートと成果物は **1始まり**に統一した。映像先頭は `f001 / 0.00s` であり、配列 index は `表示フレーム番号 - 1` である。
- 代表フレームは `f100=配列99=3.96s`、`f150=配列149=5.96s`、`f210=配列209=8.36s`。
- 比較MP4の映像列は一切ずらしていない。283フレームすべてを先頭から同一時間軸で出力し、表示ラベルだけを1始まりへ修正した。代表PNGはMP4の配列99/149/209から直接抽出した。

## 定量結果

### 代表姿勢

「投影脊柱角」は物理制約付き弱透視カメラ画像平面上の角度で、負値は画面左方向への前傾を意味する。f100では元映像の実前傾を保持することが目的であり、0°へ潰さないことが確認できる。

| 指標 | 2D観測 | 改善前3D | 改善後3D | 判定 |
|---|---:|---:|---:|---|
| f100 投影脊柱角 | -31.3° | -11.6° | -31.4° | 実前傾を保持・復元 |
| f150 投影脊柱角 | -10.2° | +2.6° | -10.2° | 構え姿勢へ接近 |
| f150 legacy脊柱前傾 | — | +26.7° | +7.6° | +27°級の過前傾を約19°低減 |
| f210 右膝角（3D） | 90〜110°級 | 145.8° | 127.0° | 改善するが残差あり |
| f210 右膝角（投影） | 106.8° | 162.7° | 107.0° | 元映像の見え方と一致 |

legacy脊柱前傾は、従来検証と同じく上流初期推定のNose→Thorax水平成分から前方軸を推定する指標である。この軸自体が単眼深度幻視を含むため、深度補正後の絶対値ではなく、カメラ画像平面の投影脊柱角と独立ランドマークを主判定に使った。なお旧版レポートで得られた負のlegacy角度は、後述する非物理な自由アフィン行列に依存する値であり、物理制約付きカメラでは採用しない。

## 描画視点差と運動自体の差の分離

### カメラ幾何の検証

従来の描画・最適化に使った自由アフィン行列は、弱透視カメラとして必要な等方性・直交性を満たさなかった。今回は回転行列の最初の2行と共通スケールに制限した物理制約付き弱透視カメラへ切り替えた。

| 指標 | 自由アフィン | 物理制約付き弱透視 |
|---|---:|---:|
| カメラ行ノルム比 | 1.325 | 1.000 |
| カメラ行間角 | 99.0° | 90.0° |
| ベースライン再投影 weighted RMS | 59.31 px | 62.77 px |
| 精製後再投影 weighted RMS | 0.350 px | 0.341 px |
| f210 右膝角（3D） | 113.0° | 127.0° |
| f210 右下腿の深度成分割合 | 0.455 | 0.559 |

自由アフィンは行尺度比1.32・行間角99°で画像へ適合していたが、これは等方ピクセルを持つ実カメラの弱透視近似ではない。物理制約付きでもベースライン誤差は59.3pxから62.8px（+3.5px）へ増えるだけで、入力2D観測をほぼ同等に説明できる。一方、両カメラで精製した姿勢の相互投影誤差は22〜26px級であり、カメラモデル選択が3D解釈を大きく変える。したがって、画像一致だけを根拠に自由アフィンを正しい視点とみなさず、描画・最適化には物理制約付き弱透視を採用した。

### 元映像からの独立ランドマーク評価

最適化入力2D点との再投影一致は独立評価にカウントせず、元映像上で腕・膝・足首を目視読取した20点を評価に使った。読取は最適化・補正へ入力していないが、厳密な盲検手続きではない。読取誤差を8〜14pxと見積もり、`independent_video_landmarks.json` に保持した。

| 指標 | 改善前 | 改善後 |
|---|---:|---:|
| 独立ランドマーク平均誤差 | 57.5 px | 5.8 px |
| 独立ランドマーク中央誤差 | 47.6 px | 4.2 px |
| 腕ランドマーク平均誤差 | 51.6 px | 7.9 px |
| 膝ランドマーク平均誤差 | 59.1 px | 4.8 px |
| 読取誤差内の割合 | 0.0% | 70.0% |

`independent_landmark_overlay.png` は、緑=元映像の手動読取、赤=改善前投影、シアン=改善後投影である。膝・足首では改善後点が元映像上の関節位置へ重なる。最大残差はf210右腕の23.3pxで、腕が交叉し白いリストバンド付近が遮蔽されている。読取不確実性14pxを超えるため無視はしないが、同部位は2D検出器自体の誤差も残る。

### 蹴り方向・腕・足幅の実測

相対幾何は平行移動を除去できるため、描画視点差と運動差の分離に使う。

| 1始まり時刻 | 指標 | 元映像の手動読取 | 改善前投影 | 改善後投影 | 判定 |
|---|---|---:|---:|---:|---|
| 5.96s | 足幅 | 121.8px | 126.6px（誤差+4.8px） | 121.1px（誤差-0.7px） | 足幅は元映像と一致 |
| 5.96s | 左前腕の画面角 | 101.0° | 誤差+29.6° | 誤差+6.3° | 腕方向の誤差を大幅低減 |
| 5.96s | 右前腕の画面角 | 50.3° | 誤差-26.3° | 誤差+5.4° | 腕方向の誤差を大幅低減 |
| 8.36s | 右下腿の画面角 | -29.0° | 誤差-16.2° | 誤差-2.9° | 蹴り方向の見え方は一致 |
| 8.36s | 両足首間距離 | 280.7px | 182.3px（誤差-98.4px） | 276.7px（誤差-4.1px） | 大きな描画差を解消 |

この結果、物理制約付きカメラでの**描画視点差**は、足幅・下腿方向については手動読取誤差の範囲に近い。一方で、骨格が細線・無遮蔽で描かれることによる見え方の差や、深度方向の姿勢差までは画面投影の一致だけでは否定できない。したがって残る見え方の差は、少なくとも足幅と下腿の画面投影方向については描画視点差ではなく、深度解釈または2D検出/遮蔽に起因する**運動推定自体の差**として扱う。

一方で、8.36sの右下腿は長さの55.9%相当が深度成分を持つ。画面投影は一致しても、単眼映像だけではこの深度配分を独立に観測できない。したがって3D空間での蹴り方向と右膝角127.0°は、描画差ではなく**運動推定自体の残差**である。90〜110°級まで近づけるには、追加の深度観測、マルチビュー、または身体部位の奥行情報を使う上位モデルが必要である。

## 全283フレーム品質

| 指標 | 改善前 | 改善後 |
|---|---:|---:|
| 2D再投影 weighted RMS | 62.77 px | 0.341 px |
| 2D再投影 weighted mean | 51.47 px | 0.217 px |
| 2D再投影 p90 | 100.73 px | 0.448 px |
| 骨長変動係数 平均 | 0.157 | 0.087 |
| 骨長変動係数 最大 | 0.272 | 0.169 |
| 関節ステップ平均 | 0.0175 m/frame | 0.0224 m/frame |
| 関節ステップ最大 | 0.115 m/frame | 0.151 m/frame |
| 関節加速度平均 | 0.00477 | 0.00367 |
| 関節加速度最大 | 0.0499 | 0.0649 |

再投影誤差は最適化で使用した物理弱透視モデル上のモデル内指標であり、独立した外部計測ではない。独立評価は前節の手動ランドマークである。骨長は平均・最大とも改善した。ステップ最大は手首の高速スイングを2D観測へ合わせた結果である。

## RFoot加速度ピーク

最大加速度は1始まりf200（配列199）のRFootで、改善前0.0499に対し初版精製では0.0883まで増えた。成分分解では深度成分が-0.002に対し、カメラ画像平面垂直成分が-0.064であり、主因は深度幻視ではなく元映像でも確認できる接地〜離地の急反転だった。f199〜f201の右足首2D垂直二次差分だけでも、物理カメラ換算で約0.098 m/frame²の変化を含む。

時間平滑重みを引き上げ、ピークを0.0649まで抑制した。さらに強く平滑化できるが、高速関節での投影ずれが増えるため採用しなかった。

| 速度/加速度重み | 最大加速度 | weighted RMS | p99投影誤差 | 最大投影誤差 |
|---|---:|---:|---:|---:|
| 300 / 3,000 | 0.0883 | 0.094px | 0.36px | 1.59px |
| 3,000 / 30,000（採用） | 0.0649 | 0.341px | 1.34px | 5.53px |
| 10,000 / 100,000 | 0.0542 | 0.664px | 2.63px | 10.30px |
| 30,000 / 300,000 | 0.0446 | 1.361px | 5.45px | 18.86px |

採用値はピークを26%抑制しつつ、weighted RMSを0.34px、p99を1.34pxに留める。これ以上の抑制は、目視で確認できる実際の離地反転まで平滑化するため、CPU+単眼既存素材での実測上限と判断した。

## 成果物

| ファイル | SHA-256 |
|---|---|
| `positions_final_baseline.npz` | `d16a8e450bdf614d85309c7d1be3384874829ceb1cc6fb9da72fa5698468fe10` |
| `keypoints_2d_processed.npz` | `66a3085aff9144bbabec7d8f25b3e104cd82e8e09f9a73e598c3125904a31fc2` |
| `positions_final_refined.npz` | `c4325cf4e51ff10594dfb15639756a97e851d80f020d147b7fdb2053c304b008` |
| `upstream_pose_before_after.mp4` | `71ceafc749f3da5b8239dcfffb217cf3496ffdab027f8a27a55c991da962b25f` |
| `comparison_f100.png` | `8852fa495533693c29f9b53cbb27df808aa334826fd153e59861bccb1bde6fba` |
| `comparison_f150.png` | `f50c128e36b90537f999defbc4259d6e9d6e763b5dcdf282a3b30d311d382227` |
| `comparison_f210.png` | `f6d1dd97bb6a2dfcd59d84456e4279783ef4fedfb54050ca6fd32841e61cb8d5` |
| `independent_landmark_overlay.png` | `a97d123d03791b780213141d4da3caa5d99ef35f88400b0d3b01bb7fbae89ba0` |
| `independent_video_landmarks.json` | `e20633886447951fd0f9ffef78e213357e000420b057a08a812babffdeb6899e` |
| `independent_landmark_evaluation.json` | `c6101130ed5591d9db12f27d8735a88a4524190b5356811e26c6438d60699d46` |
| `camera_geometry_validation.json` | `f915eaecb7ee838a984529e3d8025b70b5bfa6783652f040162dc398a2432631` |
| `rfoot_acceleration_analysis.json` | `b5d7130e84dffaab7ef1859d1f6735585df8c0f5fbd8b0ad90625168ef4aa3fc` |
| `refinement_metrics.json` | `ff6b283dd92b9c87b746e660fdd70eded1d5e5464e02c6738ff17a5b69fa35f5` |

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

PYTHONPATH=src python scripts/evaluate_independent_landmarks.py \
  --annotations data/benchmark/upstream_pose_refinement/independent_video_landmarks.json \
  --before data/benchmark/upstream_pose_refinement/positions_final_baseline.npz \
  --after data/benchmark/upstream_pose_refinement/positions_final_refined.npz \
  --keypoints data/benchmark/upstream_pose_refinement/keypoints_2d_processed.npz \
  --output data/benchmark/upstream_pose_refinement/independent_landmark_evaluation.json

PYTHONPATH=src:. python scripts/validate_camera_geometry.py \
  --positions data/benchmark/upstream_pose_refinement/positions_final_baseline.npz \
  --keypoints data/benchmark/upstream_pose_refinement/keypoints_2d_processed.npz \
  --annotations data/benchmark/upstream_pose_refinement/independent_video_landmarks.json \
  --output data/benchmark/upstream_pose_refinement/camera_geometry_validation.json

PYTHONPATH=src python scripts/analyze_rfoot_acceleration.py \
  --positions data/benchmark/upstream_pose_refinement/positions_final_baseline.npz \
  --keypoints data/benchmark/upstream_pose_refinement/keypoints_2d_processed.npz \
  --output data/benchmark/upstream_pose_refinement/rfoot_acceleration_analysis.json
```

## 検証

- `ruff check src/ scripts/refine_upstream_pose.py scripts/render_upstream_pose_comparison.py scripts/evaluate_independent_landmarks.py scripts/render_independent_landmark_overlay.py scripts/analyze_rfoot_acceleration.py scripts/validate_camera_geometry.py`: PASS
- `pytest tests/ -m "not gpu" --ignore=tests/test_gui_e2e.py -q`: 138 passed
- 目視: f100の前傾スイング、f150の構え、f210の右脚膝上げと下腿方向が、元映像・改善前・改善後の同一時間軸パネルで確認できる
- 独立ランドマーク: `independent_landmark_overlay.png` で膝・足首の改善後投影が元映像の関節位置へ重なることを確認できる

## CPU+既存素材での上限と残差

1. 単眼映像ではカメラ光軸方向の深度は原理的に未観測である。f210右下腿は長さの55.9%相当が深度成分を持ち、画面投影が一致しても3D方向は一意に決まらない。
2. 物理制約付き弱透視でもレンズ歪み・透視短縮・カメラ微動は表さない。本映像は固定カメラなので実用上は有効だが、手持ち・ズーム映像への一般化は未検証である。
3. H36MのSpine/Thorax/HeadはCOCO関節から合成した中間点であり、解剖学的な脊柱そのものではない。肩幅・骨盤幅の個人差も未同定である。
4. f210右腕は交叉と遮蔽のため独立読取でも不確実性が大きく、改善後投影に最大23.3pxの残差がある。2D検出器自体の誤差を上流精製だけで除去できるとは限らない。
5. RFootの接地/離地反転は実運動に見えるため、加速度ピークをさらに強く平滑化すると実際の高速運動を潰す。採用値0.0649は投影誤差との折衷である。
6. 既存パイプラインのルートモーション視差補正後の世界座標に対して弱透視カメラを当てているため、大きな並進がある映像ではカメラ距離・移動量・深度の分解が一意でない。長距離移動を含む入力では別途検証が必要である。
