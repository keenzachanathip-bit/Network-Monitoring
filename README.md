# keen's Network Monitoring System

ระบบตรวจสอบเครือข่ายเขียนด้วย Python รันได้ทั้ง Windows และ Linux ใช้ ping ตรวจหลายเป้าหมายพร้อมกัน บันทึกผลลง SQLite และแสดงผลด้วย Streamlit

## ระบบทำอะไร

- Ping ทุกเป้าหมายพร้อมกันทุก `INTERVAL` วินาที และบันทึกสถานะกับ latency
- คำนวณ packet loss จากผลตรวจล่าสุด `WINDOW` ครั้ง
- แจ้งสถานะ DOWN เมื่อ ping ไม่สำเร็จติดกัน `FAIL_THRESHOLD` ครั้ง และบันทึก RECOVERY เมื่อกลับมาใช้งานได้
- เก็บผลตรวจ เหตุการณ์ และ incident ใน SQLite โดยบันทึกเวลาเป็น UTC (ISO-8601)
- Dashboard เลือกดูทีละเป้าหมาย มีกราฟ latency และ packet loss และแสดงเวลาตามโซนเวลาที่ตั้งไว้

## โครงสร้างไฟล์

| ไฟล์ | หน้าที่ |
| --- | --- |
| `monitor.py` | ตรวจเครือข่ายและบันทึกข้อมูล (ใช้แค่ standard library) |
| `dashboard.py` | แสดงผลด้วย Streamlit |
| `tests/` | pytest และ ping output ตัวอย่างใน `tests/fixtures/` |
| `requirements.txt` | ไลบรารีที่ Dashboard ต้องใช้ (ล็อกเวอร์ชันแล้ว) |
| `requirements-dev.txt` | เครื่องมือพัฒนา: pytest, ruff |
| `pyproject.toml` | ตั้งค่า ruff และ pytest |

## การตั้งค่า (environment variables)

| ตัวแปร | ค่าเริ่มต้น | ความหมาย |
| --- | --- | --- |
| `TARGETS` | `192.168.56.10` | เป้าหมาย คั่นด้วยจุลภาค เช่น `192.168.56.1,8.8.8.8` |
| `INTERVAL` | `5` | ระยะห่างระหว่างรอบตรวจ (วินาที) |
| `TIMEOUT_MS` | `1000` | เวลารอ reply ต่อ ping หนึ่งครั้ง (บน Linux ปัดขึ้นเป็นวินาทีเต็ม) |
| `FAIL_THRESHOLD` | `3` | จำนวนครั้งที่พลาดติดกันก่อนนับเป็น DOWN |
| `WINDOW` | `60` | จำนวนผลตรวจที่ใช้คำนวณ packet loss |
| `DB_PATH` | `network_monitor.db` ข้างไฟล์โค้ด | ตำแหน่งฐานข้อมูล (ใช้ทั้ง monitor และ dashboard) |
| `DISPLAY_TZ` | `Asia/Bangkok` | โซนเวลาที่ Dashboard ใช้แสดงผล |
| `STALE_AFTER` | `20` | Dashboard ขึ้น MONITORING STALE ถ้าไม่มีข้อมูลใหม่นานกว่านี้ (วินาที) |

## วิธีรันบน Windows

ติดตั้งไลบรารี:

```powershell
python -m pip install -r requirements-dev.txt
```

รันตัวตรวจสอบ (ใช้ค่าเริ่มต้น หรือตั้ง `TARGETS` ก่อน):

```powershell
$env:TARGETS = "192.168.56.10,192.168.56.1"
python monitor.py
```

เปิด Terminal อีกหน้าต่างเพื่อรัน Dashboard:

```powershell
python -m streamlit run dashboard.py
```

กด `Ctrl+C` เพื่อหยุด

## Test และ Lint

```powershell
python -m pytest
```

```powershell
python -m ruff check .
```

Test ใช้ ping output ที่เก็บไว้ใน `tests/fixtures/` จึงไม่ต้องต่อเครือข่าย ไฟล์ของ Windows เก็บมาจากเครื่องจริง ไฟล์ `linux_*.txt` เขียนตามรูปแบบของ iputils และควรเปลี่ยนเป็น output จริงจาก Ubuntu VM

## ข้อมูลในฐานข้อมูล

- `probes`: ผลการตรวจแต่ละครั้ง (latency `<1 ms` เก็บเป็น 0.5 เพื่อให้วาดกราฟได้)
- `events`: เหตุการณ์ ONLINE, DOWN และ RECOVERY
- `incidents`: ช่วงเวลาที่ตรวจพบว่าเป้าหมายเข้าไม่ถึง

## ข้อจำกัดที่รู้อยู่

- ถ้าหยุด monitor ระหว่างที่เป้าหมาย DOWN แถวใน `incidents` จะไม่มี `recovered_at`
- การอ่าน ping output รองรับเฉพาะข้อความภาษาอังกฤษ (Windows ที่ตั้งภาษาอื่นอาจอ่านไม่ได้)
