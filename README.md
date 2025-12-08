# ChronoPulse — macOS Screen Time Reader

小工具，用 Python 直接读取 macOS 的本地「屏幕使用时间」数据（`knowledgeC.db`），按应用聚合使用时长（默认合并 `/app/usage`, `/app/webUsage`, `/app/mediaUsage` 三类事件）。

## 前提
- macOS（已启用屏幕使用时间）。
- Python 3.9+。
- 需要给你运行脚本的终端/IDE 进程 **完全磁盘访问权限**（隐私与安全性 → 完全磁盘访问权限），否则无法读取 `~/Library/Application Support/Knowledge/knowledgeC.db`。

## 快速开始
```bash
# 自然日（默认是今天）
python3 main.py
python3 main.py --date 2024-05-05

# 滚动最近 24 小时
python3 main.py --last-24h

# 其他参数
python3 main.py --limit 30          # 控制输出的应用数量
python3 main.py --db-path /path/to/knowledgeC.db  # 指定数据库文件
```

运行后会输出每个应用（Bundle ID）的时长统计（HH:MM:SS）。

## 数据来源说明
- 数据来自 `~/Library/Application Support/Knowledge/knowledgeC.db`。
- 默认合并 `/app/usage`（前台活跃）、`/app/webUsage`（网页使用）、`/app/mediaUsage`（媒体播放）三类事件，再做时间重叠裁剪。
- 脚本使用只读、不可变方式打开数据库，不会修改原文件；依赖 WAL 文件的实时数据也会被读取。

## 其他
- 如果结果为空，通常是未授权完全磁盘访问或当天暂无记录。
- 若想在其他脚本中复用逻辑，可直接导入 `main.py` 里的函数。
