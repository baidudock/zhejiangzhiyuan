# 61. 数据库精简与备份恢复 SOP（2026-12-28）

适用范围：`data/gaokao.db`（唯一活动库，SQLite WAL 模式）与 `data/snapshots/`（D 级回滚快照）。
本文记录 2026-12-28 的实测瘦身结果、异地备份流程与一键工具，作为后续运维标准动作。

---

## 1. 铁律（先读）

1. **绝不能用 `cp` 直接复制 WAL 活动库**：`data/gaokao.db` 处于 `journal_mode=wal`，未 checkpoint 的 `-wal` 可能含最新提交。一致性副本必须用 `VACUUM INTO` 或 `tools/db_snapshot.py`（SQLite backup API）。
2. **先异地备份，再精简**：主库真空、快照收敛、旧资产归档之前，必须先完成一份经校验的异地备份包。
3. **百度网盘同步空间只放只读压缩包**：`D:/BaiduSyncdisk/zhejiangzhiyuan_backup/` 只放 `.zip` + 校验清单，**绝不把活库放进同步目录**；同步空间是双向同步，本地误删会传播到云端，且写一半的库可能被同步上传。
4. **云端只备份结构化库与决策文档**，不上传带第三方版权的 A 级 PDF/OCR 原件。

---

## 2. 2026-12-28 实测精简结果

| 对象 | 精简前 | 精简后 | 释放 | 方法 |
|---|---:|---:|---:|---|
| 主库 `data/gaokao.db` | 316.2 MB（80,939 页，空闲 10,370 页） | **256.2 MB**（65,590 页，空闲 0） | 60.0 MB | `VACUUM INTO` 后原子替换，恢复 `journal_mode=WAL` |
| `data/snapshots/` | 12 份 × 316.2 MB = **3.8 GB** | **3 份 × 256.2 MB = 768.6 MB** | **3.02 GB** | 保留最近 3 份并逐份真空；其余 9 份由页级差异归档完整保留 |
| 页级差异归档（项目外） | — | **65.6 MB** | 相对 12 份全量省 **3.73 GB** | 1 份基库 zip（63.3 MB）+ 12 份差异（2.28 MB），12/12 SHA-256 重建校验通过 |
| 合计（项目内） | ~4.1 GB | ~1.02 GB | **~3.1 GB** | 全部 12 个回滚点仍可精确还原 |

**关键发现**：逐页比对 12 份快照，活动库与最新快照仅差 2 页（8 KB）；12 份相对最新快照的全部不同页合计仅 2,806 页（10.96 MB，zlib 压缩后 2.28 MB）。所以「12 份全量拷贝」几乎是同一份库重复 12 次。

行数与口径零变化：63 张表、32 个视图、约 113.3 万行，`PRAGMA quick_check=ok`，文档 42 的 BB95 守卫与 `test_db_inventory_doc_alignment.py` 保持一致。

---

## 3. 异地备份标准流程

工具：`tools/offsite_backup.py`（只读活动库，生成 + 解压复核一步完成）。

```bash
# 生成当日备份包（默认 D:/BaiduSyncdisk/zhejiangzhiyuan_backup/<YYYY-MM-DD>/）
C:\Python314\python.exe tools/offsite_backup.py create

# 指定其它目标目录
C:\Python314\python.exe tools/offsite_backup.py create --dest D:/my_backup

# 复核已有备份包（zip 完整性 + SHA-256 + quick_check + 关键表行数）
C:\Python314\python.exe tools/offsite_backup.py verify D:/BaiduSyncdisk/zhejiangzhiyuan_backup/2026-12-28
```

输出 5 个文件：
- `gaokao_db_<日期>.zip`：内含 `VACUUM INTO` 紧凑副本 `gaokao.db`（约 47.6 MB，原始 316.2 MB 的 15%）；
- `decisions_and_memory_<日期>.zip`：工作区根目录 7 份拍板 md + `.workbuddy-ai/memory/` 全部日志 + 仓库内 `data/schema.sql` 与权威源台账（27 个文件，约 176 KB）；
- `SHA256SUMS.txt`：两个压缩包及解压后 `gaokao.db` 的 SHA-256；
- `backup_meta.json`：备份时间、库规模、关键表行数与哈希；
- `BACKUP_README.md`：面向恢复操作的说明。

**上传后必做**：打开百度网盘客户端确认同步完成，并在网页端核对 5 个文件存在且大小一致；确认前不要删除本地备份包。

---

## 4. 快照页级差异归档（保留全部回滚点）

工具：`tools/snapshot_page_archive.py`，归档根目录默认
`D:/work/projects/zhejiangzhiyuan_archive/snapshot_page_archive/`（与 `tools/project_slim.py` 的 `DEFAULT_ARCHIVE` 同级）。

```bash
# 从当前 data/snapshots 生成「基库 zip + 每份差异页」归档
C:\Python314\python.exe tools/snapshot_page_archive.py create

# 逐份重建并比对 SHA-256 + quick_check
C:\Python314\python.exe tools/snapshot_page_archive.py verify

# 还原任意历史回滚点到指定路径
C:\Python314\python.exe tools/snapshot_page_archive.py restore <快照文件名或标签> --out <目标路径>
```

归档内容：`manifest.json`（含每份快照原始 SHA-256、sidecar 元数据、差异页号索引）、`base.db.zip`（最新快照基库）、`deltas/*.bin`（每份的 zlib 压缩差异页）。
重建算法：解压基库 → 按 `diff_pages` 在 `page_no × 4096` 偏移处写回差异页 → 校验 SHA-256 与 `quick_check`。

---

## 5. 事故恢复流程

1. 从百度网盘下载当日备份包到同一目录，按 `SHA256SUMS.txt` 校验两个 zip 的哈希。
2. 解压数据库 zip，校验 `gaokao.db` 哈希，运行 `PRAGMA quick_check;` 确认 `ok`。
3. 停止占用活库的 Web 服务（如 8877）与 ETL 进程；把现有 `data/gaokao.db` 及 `-wal/-shm` 移到安全位置留档。
4. 将解压出的 `gaokao.db` 放到 `data/gaokao.db`；首次连接执行 `PRAGMA journal_mode=WAL;` 恢复 WAL 模式。
5. 运行 `python tools/healthcheck.py --strict` 与 `python tools/verify_all.py --tier core` 验证。
6. 如需回到某个更早的「改库前」状态，用 `tools/snapshot_page_archive.py restore <标签> --out data/gaokao.db` 精确还原并校验。
7. 解压文档 zip，把 `workspace_decisions/` 与 `workspace_memory/` 回填到工作区根目录与 `.workbuddy-ai/memory/`。

---

## 6. 门禁验证

- 精简前：`healthcheck.py --strict` PASS；`verify_all.py --tier core` **PASS 35/35**，活库未改动。
- 精简后：`healthcheck.py --strict` PASS；`verify_all.py --tier core` **PASS 35/35**，活库未改动（结果详见 `output/post_slim_healthcheck.log`、`output/post_slim_core.log`）。
- 页级差异归档：`verify` **12/12** 回滚点 SHA-256 与 `quick_check` 全通过。
