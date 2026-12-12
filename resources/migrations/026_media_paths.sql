-- 0.5.x 的批量传图在 Windows 上写入反斜杠路径，数据目录搬到 Linux 后找不到图片。
-- 同一内容已用正斜杠登记的不会出现：hash 是主键，每张图片只有一行。
UPDATE media_blobs SET relative_path=REPLACE(relative_path, '\', '/')
WHERE INSTR(relative_path, '\') > 0;
