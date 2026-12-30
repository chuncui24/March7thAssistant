# 自定义皮肤目录（skins/）

把任何角色皮肤文件夹放到本目录下（例如 `skins/hunt_march7th/`），桌宠右键菜单「切换皮肤」就会自动显示它，不需要改代码。

## 文件规范（与原 Launcher 兼容）

- 支持 `.png` 和 `.webp`（同一姿势同时存在时 `.png` 优先，方便生完图直接预览）。
- 只要目录里至少包含 **1 张**图片即可被识别，缺失姿态自动回退到本皮肤的 `chibi_full`（若连 `chibi_full` 也没有则回退到默认皮肤）。
- 常用姿态文件名：
  - `chibi_full.png`：全身站立 / 空闲待机
  - `chibi_typing.png`：任务运行中
  - `chibi_wave.png`：挥手 / 任务完成
  - `chibi_lost.png`：发懵 / 任务失败
  - `chibi_dizzy.png`：眼花（连点 5 下彩蛋）
  - 其余 11 个兼容名称见主仓库 `assets/app/images/mascot/README.md`（`chibi_ok`、`chibi_camera`、`chibi_gift`、`chibi_serious`、`chibi_search`、`chibi_viewfinder`、`chibi_cloud`、`chibi_later`、`chibi_stamp`、`chibi_startled`、`chibi_box`）。

## 可选 `skin.json`

不放 `skin.json` 也能直接用（菜单显示名取文件夹名）。想自定义显示名、气泡强调色、缩放比例或戳一戳台词时，可以放一个：

```json
{
  "name": "三月七·巡猎",
  "author": "your-name",
  "scale": 1.0,
  "accent": "#e07aa0",
  "poke_text": "别戳啦，本姑娘在练剑呢！"
}
```
