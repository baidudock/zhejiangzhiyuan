"""
根据2025年录取文件更新高校省份信息
"""

import pandas as pd
import sqlite3

db_file = r'D:\work\OneDrive\Desktop\projects\zhejiangzhiyuan\gaokao_system\data\gaokao_integrated.db'

print("更新高校省份信息...")

conn = sqlite3.connect(db_file)
cur = conn.cursor()

# 从2025录取文件提取省份信息
df1 = pd.read_excel(r'C:\Users\Lenovo\OneDrive\Info\填报志愿\data\历年录取信息\2025普通一段.xlsx')
df2 = pd.read_excel(r'C:\Users\Lenovo\OneDrive\Info\填报志愿\data\历年录取信息\2025普通二段.xls')

# 合并两个文件的省份信息
province_map = {}

for df in [df1, df2]:
    for _, row in df.iterrows():
        school_name = row['学校名称']
        province = row['省份或地区']

        if pd.isna(school_name) or school_name == '':
            continue
        if pd.isna(province):
            province = '未知'

        province = str(province).strip()
        if school_name not in province_map:
            province_map[school_name] = province

print(f"从2025年录取文件提取了 {len(province_map)} 所高校的省份信息")

# 统计省份分布
from collections import Counter
provinces = Counter(province_map.values())
print("\n省份分布:")
for p, c in provinces.most_common():
    print(f"  {p}: {c}所")

# 更新数据库
updated = 0
not_found = 0

for school_name, province in province_map.items():
    cur.execute(
        'UPDATE zhejiang_recruiting_schools SET province = ? WHERE school_name = ?',
        (province, school_name)
    )
    if cur.rowcount > 0:
        updated += 1
    else:
        # 尝试模糊匹配
        cur.execute(
            'SELECT id FROM zhejiang_recruiting_schools WHERE school_name LIKE ?',
            (f'%{school_name}%',)
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                'UPDATE zhejiang_recruiting_schools SET province = ? WHERE school_name LIKE ?',
                (province, f'%{school_name}%')
            )
            if cur.rowcount > 0:
                updated += 1
            else:
                not_found += 1
        else:
            not_found += 1

conn.commit()

print(f"\n更新完成: {updated} 所高校已更新, {not_found} 所未找到")

# 验证
cur.execute('SELECT COUNT(*) FROM zhejiang_recruiting_schools WHERE province = \"未知\"')
unknown = cur.fetchone()[0]
print(f"未知省份高校剩余: {unknown} 所")

conn.close()