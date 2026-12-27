# SEC EDGAR 13F-HR Tracker & Consensus Analyzer

4대 투자 성향 그룹(총 13개 펀드)의 SEC EDGAR `13F-HR` / `13F-HR/A` 공시 데이터를 수집하고, 직전 분기 대비 포지션 변화 및 공통 보유(Consensus) 종목을 추출하는 Python 파이프라인입니다.

## 설치

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 실행

```bash
# 전체 13개 펀드 수집 및 분석 (결과: output/report_13f.json)
python -m src.main

# 커스텀 User-Agent 지정
SEC_USER_AGENT="My13FTracker yourname@domain.com" python -m src.main

# 옵션 포지션 포함 실행
python -m src.main --include-options

# 특정 그룹 또는 펀드만 실행
python -m src.main --groups group_3
python -m src.main --funds berkshire_hathaway,pershing_square
```

선택적으로 `OPENFIGI_API_KEY` 환경변수를 설정하면 OpenFIGI 배치 크기가 10 → 100으로 확대되어 최초 매핑 속도가 빨라집니다.

## 단위 테스트

```bash
pytest -v
```
