"""
重新构建在浙招生高校名单
从历年录取信息文件中提取高校信息，并从schools表获取省份
"""

import pandas as pd
import sqlite3
import os
from datetime import datetime

data_dir = r'C:\Users\Lenovo\OneDrive\Info\填报志愿\data\历年录取信息'
db_file = r'D:\work\OneDrive\Desktop\projects\zhejiangzhiyuan\gaokao_system\data\gaokao_integrated.db'

print(f"重建在浙招生高校名单 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
print("=" * 60)

# 获取 schools 表中的高校省份信息
conn = sqlite3.connect(db_file)
cur = conn.cursor()

cur.execute('SELECT code, name, province FROM schools')
school_province_map = {}  # name -> province
school_code_map = {}       # code -> name
for row in cur.fetchall():
    code, name, province = row
    if name:
        school_province_map[name] = province or '未知'
    if code:
        school_code_map[str(code)] = name

# 也建立 code -> province 的映射
code_province_map = {}
cur.execute('SELECT code, province FROM schools WHERE code IS NOT NULL')
for row in cur.fetchall():
    code_province_map[str(row[0])] = row[1] or '未知'

print(f"已加载 {len(school_province_map)} 所高校的省份信息")

# 定义文件与年份的映射
files = [
    ('2021普通一段.xls', 2021, '一段'),
    ('2021普通二段.xlsx', 2021, '二段'),
    ('2022普通一段.xls', 2022, '一段'),
    ('2022普通二段.xls', 2022, '二段'),
    ('2023普通一段.xls', 2023, '一段'),
    ('2023普通二段.xls', 2023, '二段'),
    ('2024普通一段.xls', 2024, '一段'),
    ('2024普通二段.xls', 2024, '二段'),
    ('2025普通一段.xlsx', 2025, '一段'),
    ('2025普通二段.xls', 2025, '二段'),
]

# 收集所有高校信息
school_info = {}  # school_code -> {name, year_batches, records_count}
name_to_codes = {}  # name -> list of codes (for duplicate detection)

for filename, year, batch in files:
    filepath = os.path.join(data_dir, filename)
    if not os.path.exists(filepath):
        print(f"文件不存在: {filename}")
        continue

    print(f"读取 {filename}...")
    try:
        df = pd.read_excel(filepath)
        # 过滤空名称记录
        df = df[df['学校名称'].notna() & (df['学校名称'] != '')]
    except Exception as e:
        print(f"  读取失败: {e}")
        continue

    # 按学校代号和学校名称分组统计
    for school_code, group in df.groupby('学校代号'):
        school_code = str(school_code)
        school_name = group['学校名称'].iloc[0]

        if school_code not in school_info:
            school_info[school_code] = {
                'name': school_name,
                'years': set(),
                'batches': set(),
                'records': 0
            }

        school_info[school_code]['years'].add(year)
        school_info[school_code]['batches'].add(batch)
        school_info[school_code]['records'] += len(group)

        # 记录同一名称对应的多个代码
        if school_name not in name_to_codes:
            name_to_codes[school_name] = []
        if school_code not in name_to_codes[school_name]:
            name_to_codes[school_name].append(school_code)

# 合并同一名称的多代码学校，生成以学校名称为主键的记录
schools_by_name = {}  # name -> {info}

for school_code, info in school_info.items():
    school_name = info['name']

    if school_name not in schools_by_name:
        schools_by_name[school_name] = {
            'name': school_name,
            'codes': [],
            'years': set(),
            'batches': set(),
            'records': 0
        }

    schools_by_name[school_name]['codes'].append(school_code)
    schools_by_name[school_name]['years'].update(info['years'])
    schools_by_name[school_name]['batches'].update(info['batches'])
    schools_by_name[school_name]['records'] += info['records']

print(f"\n共发现 {len(school_info)} 个学校代码，合并为 {len(schools_by_name)} 所高校")

# 获取层次信息
cur.execute('SELECT name, tier, is_985, is_211, is_double_first_class FROM schools')
school_tier_map = {}
for row in cur.fetchall():
    name, tier, is_985, is_211, is_double_first = row
    school_tier_map[name] = {
        'tier': tier,
        'is_985': is_985,
        'is_211': is_211,
        'is_double_first_class': is_double_first
    }

# 判断高校层次的函数
def get_tier_info(school_name):
    if not isinstance(school_name, str):
        return 0, 0, 0
    # 精确匹配
    if school_name in school_tier_map:
        t = school_tier_map[school_name]
        return t['is_985'] or 0, t['is_211'] or 0, t['is_double_first_class'] or 0

    # 部分匹配
    for name, info in school_tier_map.items():
        if isinstance(name, str) and (school_name in name or name in school_name):
            return info['is_985'] or 0, info['is_211'] or 0, info['is_double_first_class'] or 0

    return 0, 0, 0

# 获取省份信息的函数
def get_province(school_name, school_code):
    if not isinstance(school_name, str):
        return '未知'

    # 明确标注省份的
    if school_name.startswith('上海'):
        return '上海市'
    if school_name.startswith('北京'):
        return '北京市'
    if school_name.startswith('重庆'):
        return '重庆市'
    if school_name.startswith('天津'):
        return '天津市'

    # 尝试匹配schools表
    if school_name in school_province_map:
        return school_province_map[school_name]

    # 尝试用code匹配
    if school_code in code_province_map:
        return code_province_map[school_code]

    # 部分匹配
    for name, province in school_province_map.items():
        if isinstance(name, str) and (school_name in name or name in school_name):
            return province

    # 根据名称特征推断省份
    if '学院' in school_name or '大学' in school_name:
        # 职业技术/职业学院通常在学校名称中包含城市名
        if '浙江' in school_name or '嘉兴' in school_name or '宁波' in school_name or '温州' in school_name or '绍兴' in school_name or '台州' in school_name or '丽水' in school_name or '金华' in school_name or '衢州' in school_name or '舟山' in school_name or '湖州' in school_name:
            return '浙江省'
        if '上海' in school_name:
            return '上海市'
        if '江苏' in school_name or '南京' in school_name or '苏州' in school_name or '无锡' in school_name or '常州' in school_name or '南通' in school_name or '徐州' in school_name or '扬州' in school_name or '镇江' in school_name or '盐城' in school_name or '淮安' in school_name or '泰州' in school_name or '连云港' in school_name:
            return '江苏省'
        if '广东' in school_name or '广州' in school_name or '深圳' in school_name or '珠海' in school_name or '东莞' in school_name or '佛山' in school_name or '中山' in school_name:
            return '广东省'
        if '湖北' in school_name or '武汉' in school_name:
            return '湖北省'
        if '湖南' in school_name or '长沙' in school_name:
            return '湖南省'
        if '江西' in school_name or '南昌' in school_name or '赣州' in school_name:
            return '江西省'
        if '山东' in school_name or '济南' in school_name or '青岛' in school_name:
            return '山东省'
        if '福建' in school_name or '福州' in school_name or '厦门' in school_name or '泉州' in school_name:
            return '福建省'
        if '安徽' in school_name or '合肥' in school_name:
            return '安徽省'
        if '四川' in school_name or '成都' in school_name:
            return '四川省'
        if '河南' in school_name or '郑州' in school_name:
            return '河南省'
        if '辽宁' in school_name or '沈阳' in school_name or '大连' in school_name:
            return '辽宁省'
        if '黑龙江' in school_name or '哈尔滨' in school_name:
            return '黑龙江省'
        if '河北' in school_name or '石家庄' in school_name:
            return '河北省'
        if '陕西' in school_name or '西安' in school_name:
            return '陕西省'
        if '吉林' in school_name or '长春' in school_name:
            return '吉林省'
        if '云南' in school_name or '昆明' in school_name:
            return '云南省'
        if '贵州' in school_name or '贵阳' in school_name:
            return '贵州省'
        if '广西' in school_name or '南宁' in school_name:
            return '广西壮族自治区'
        if '海南' in school_name or '海口' in school_name:
            return '海南省'
        if '山西' in school_name or '太原' in school_name:
            return '山西省'
        if '甘肃' in school_name or '兰州' in school_name:
            return '甘肃省'
        if '新疆' in school_name or '乌鲁木齐' in school_name:
            return '新疆维吾尔自治区'
        if '内蒙古' in school_name or '呼和浩特' in school_name:
            return '内蒙古自治区'
        if '宁夏' in school_name or '银川' in school_name:
            return '宁夏回族自治区'
        if '青海' in school_name or '西宁' in school_name:
            return '青海省'
        if '西藏' in school_name or '拉萨' in school_name:
            return '西藏自治区'

    return '未知'

# 准备数据
schools_list = []
for school_name, info in schools_by_name.items():
    years = sorted(info['years'])
    first_year = min(years)
    latest_year = max(years)
    batches = ','.join(sorted(info['batches']))
    total_records = info['records']
    school_code = info['codes'][0] if info['codes'] else ''

    is_985, is_211, is_double_first = get_tier_info(school_name)
    province = get_province(school_name, school_code)

    schools_list.append({
        'school_name': school_name,
        'original_name': school_name,
        'school_code': school_code,
        'first_year': first_year,
        'latest_year': latest_year,
        'batches': batches,
        'total_records': total_records,
        'is_985': is_985,
        'is_211': is_211,
        'is_double_first_class': is_double_first,
        'province': province
    })

# 按录取记录数排序
schools_list.sort(key=lambda x: x['total_records'], reverse=True)

print(f"\n准备写入 {len(schools_list)} 所高校")

# 清空并重建表
conn.execute('DELETE FROM zhejiang_recruiting_schools')

for school in schools_list:
    conn.execute('''
        INSERT INTO zhejiang_recruiting_schools
        (school_name, original_name, school_code, first_year, latest_year, batches, total_records, is_985, is_211, is_double_first_class, province)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        school['school_name'],
        school['original_name'],
        school['school_code'],
        school['first_year'],
        school['latest_year'],
        school['batches'],
        school['total_records'],
        school['is_985'],
        school['is_211'],
        school['is_double_first_class'],
        school['province']
    ))

conn.commit()

# 统计省份分布
province_count = {}
for school in schools_list:
    prov = school.get('province', '未知')
    province_count[prov] = province_count.get(prov, 0) + 1

print("\n省份分布:")
for prov, count in sorted(province_count.items(), key=lambda x: -x[1]):
    print(f"  {prov}: {count}所")

print(f"\n已完成写入，共 {len(schools_list)} 所高校")

# 验证
cur.execute('SELECT COUNT(*) FROM zhejiang_recruiting_schools')
print(f"数据库中记录数: {cur.fetchone()[0]}")

conn.close()