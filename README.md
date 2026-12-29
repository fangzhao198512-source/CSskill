# CSskill

**从本地视频库筛出可用镜头，用两条工业设备实拍短片比较哪种开场更能引出采购问题。**

CSskill 是面向工业品外贸的 Codex 技能。它从采购问题设计分镜，协助准备英文配音、字幕和文案，并用本地脚本制作两条可对照的视频。以木颗粒生产线为例，A 先展示成品出料，B 先展示木片上料，随后回到相同的工序说明。两版共用封面和音轨。

## 快速开始

需要 Python 3.11 或更高版本。逐帧查重依赖 PyAV、NumPy 和 SciPy。独立渲染与成片检查只用 Python 标准库和 PATH 中的 FFmpeg、ffprobe，需支持 libx264、libass、AAC、ebur128、blackdetect 和 freezedetect。

将仓库克隆到技能目录，或把解压后的仓库根目录复制为 `~/.codex/skills/csskill`。建议使用独立的 Python 虚拟环境。

```powershell
git clone https://github.com/fangzhao198512-source/CSskill.git "$HOME/.codex/skills/csskill"
Set-Location "$HOME/.codex/skills/csskill"
python -m pip install -r requirements-dedup.txt
python -m unittest discover -s tests -v
```

在 Codex 新会话中使用 `$csskill`。仓库及显示名为 CSskill，技能标识使用小写。示例请求如下。

> 用 $csskill 为木颗粒生产线做两版英文实拍广告。解答鲜木是否能直接制粒。只交换开头的出料和上料镜头。结尾请买家提供原料照片和目标时产。先在本地生成并质检。

## 只做素材库逐帧去重

在仓库目录运行下面的命令，按实际位置替换素材路径。可按保留优先级填写多个原片目录。

```shell
python scripts/dedup.py ../footage --cache ../job/index --out ../job/scan-01
```

用 `usable.csv` 选镜。`excluded.csv` 记录跳过的区间，`matches.csv` 标出对应的原片和相似时间段。相同文件只解码一次，局部重复保留头尾的独有部分，低把握匹配保留复核。扫描不改原片，不上传素材，无后台常驻服务。检查覆盖率、台账和误判限制见[逐帧去重指南](references/dedup.md)。

## 制作 A/B 成片需要准备什么

| 输入 | 规格 |
| --- | --- |
| `clean-A.mp4` | 预先剪好的无声竖屏底片，1080 × 1920，恒定 30 fps，无音轨 |
| `shots-A.csv` | UTF-8 镜头日志，按 A 版播放顺序排列，3 至 48 段，每段至少 3 帧，前两段共计少于 10 秒 |
| `type.ass` | 英文 ASS 字幕，使用实际可见的 Dialogue 行显示一个经核实的国际号码 |
| `shade.png` | 1080 × 1920 的 RGBA 透明或半透明遮罩，注意不可挡住设备主体 |
| `voice.m4a` | 等长的单轨 AAC 混音，使用英文旁白及授权车间声 |

CSV 必备列为 `hash,start,end,frames,start_frame,end_frame_exclusive`。hash 填原片的 SHA-256，start 和 end 填原片的起止秒数。后三列记录成片中的帧数、起始帧、结束帧。帧号从 0 开始，右端不含。比如前两镜分别为 46、68 帧，第三镜从第 114 帧开始。源文件与时间段必须根据现场记录核对。

## 本地渲染与核验

从仓库根目录运行。把输入文件放在仓库外的 `../job`，传入已核对的国际号码。以下号码仅供示例。每次使用新的输出目录。

```shell
python scripts/dedup.py ../footage --cache ../job/index --out ../job/check-01 --shots ../job/shots-A.csv
python scripts/render_pair.py ../job/clean-A.mp4 ../job/shots-A.csv ../job/type.ass ../job/shade.png ../job/voice.m4a ../job/v1 --phone +12025550123 --dedup ../job/check-01/summary.json
```

生成 `A.mp4`、`B.mp4`、公共封面 `cover.jpg`、两份 CSV、`qa/verified.json` 和逐镜检查图。每行图片依次展示一个镜头的第一帧、中间帧与最后一帧。需要独立复核已完成的两版时，在下方传入真实的第三镜首帧。

```shell
python scripts/verify_pair.py ../job/v1/A.mp4 ../job/v1/B.mp4 ../job/v1/A.csv ../job/v1/B.csv ../job/recheck --split 114
```

- 自动检查画幅、帧率、时间戳、声音、画面冻结和黑场。逐帧比对公共尾段，比较两版 AAC 码流，列出疑似重复镜头。检查结果只适用于本次输入文件。
- 人工复看实机型号、标识、授权、字幕语言与画面位置，核听技术词和旁白，核实收件号码。脚本不包含语音合成模型、商标识别模型或 CRM 接口。
- 测试先固定文案对比开场，再固定成片对比正文。复盘使用同市场、同设备、同期实际花费除以已归因且去重的精准新客数。无有效样本时不排名。

## 项目文件

[技能指令](SKILL.md) · [工业设备分镜表](references/industrial.md) · [渲染脚本](scripts/render_pair.py) · [检查脚本](scripts/verify_pair.py) · [合成素材测试](tests/test_pair.py)

本地脚本不发布广告或发送客户消息。源片、音轨、报价、客户资料和测试报告请留在业务目录。测试只在临时目录中生成图形、测试音和虚构号码。

## 方法参考

[素材筛选与镜头去重](https://github.com/maxazure/video-editing-skill) · [导出核验](https://github.com/gitethanwoo/video-editing) · [多段混剪](https://github.com/guohwa/video-mix-edit) · [采购问题与广告脚本](https://github.com/tengbot/aiads-skills) · [广告分镜思路](https://github.com/scenario-labs/skills)

这些仓库提供方法参考。运行 CSskill 无需安装上述项目。

## 许可

代码和文档采用 [MIT License](LICENSE)。请自行确认输入视频、字体、配乐和其他素材的使用权限。
