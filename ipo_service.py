"""
ipo_service.py
==============
Service for fetching, upserting, and querying IPO listings from NSE.
Provides automated lookup for Holdings Reconciliation to auto-detect IPO allotments.
"""

import logging
import time
from datetime import datetime
from typing import Dict, Any, List, Optional
from sqlalchemy import text

logger = logging.getLogger(__name__)

# Standard fallback seed list for notable Indian IPOs across the last 10 years (2015–2024)
# Ensures the table is populated even if NSE API is unreachable/offline
SEED_IPOS = [
    # ── 2024 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "NTPCGREEN", "company_name": "NTPC Green Energy Limited", "isin": "INE0ON801011", "listing_date": "2024-11-27", "issue_price": 108.0, "lot_size": 138, "issue_type": "IPO"},
    {"symbol": "SWIGGY", "company_name": "Swiggy Limited", "isin": "INE00H001014", "listing_date": "2024-11-13", "issue_price": 390.0, "lot_size": 38, "issue_type": "IPO"},
    {"symbol": "AFCONS", "company_name": "Afcons Infrastructure Limited", "isin": "INE101I01011", "listing_date": "2024-11-04", "issue_price": 463.0, "lot_size": 32, "issue_type": "IPO"},
    {"symbol": "WAAREEENER", "company_name": "Waaree Energies Limited", "isin": "INE0CG101018", "listing_date": "2024-10-28", "issue_price": 1503.0, "lot_size": 9, "issue_type": "IPO"},
    {"symbol": "HYUNDAI", "company_name": "Hyundai Motor India Limited", "isin": "INE02T601017", "listing_date": "2024-10-22", "issue_price": 1960.0, "lot_size": 7, "issue_type": "IPO"},
    {"symbol": "BAJAJHFL", "company_name": "Bajaj Housing Finance Limited", "isin": "INE377Y01017", "listing_date": "2024-09-16", "issue_price": 70.0, "lot_size": 214, "issue_type": "IPO"},
    {"symbol": "PREMIERENE", "company_name": "Premier Energies Limited", "isin": "INE0D8S01010", "listing_date": "2024-09-03", "issue_price": 450.0, "lot_size": 33, "issue_type": "IPO"},
    {"symbol": "FIRSTCRY", "company_name": "Brainbees Solutions Limited", "isin": "INE00M801019", "listing_date": "2024-08-13", "issue_price": 465.0, "lot_size": 32, "issue_type": "IPO"},
    {"symbol": "OLAELEC", "company_name": "Ola Electric Mobility Limited", "isin": "INE010V01017", "listing_date": "2024-08-09", "issue_price": 76.0, "lot_size": 195, "issue_type": "IPO"},
    {"symbol": "EMCURE", "company_name": "Emcure Pharmaceuticals Limited", "isin": "INE549U01020", "listing_date": "2024-07-10", "issue_price": 1008.0, "lot_size": 14, "issue_type": "IPO"},
    {"symbol": "IXIGO", "company_name": "Le Travenues Technology Limited", "isin": "INE0HV301016", "listing_date": "2024-06-18", "issue_price": 93.0, "lot_size": 161, "issue_type": "IPO"},
    {"symbol": "AWFIS", "company_name": "Awfis Space Solutions Limited", "isin": "INE108V01019", "listing_date": "2024-05-30", "issue_price": 383.0, "lot_size": 39, "issue_type": "IPO"},
    {"symbol": "TBOTEK", "company_name": "TBO Tek Limited", "isin": "INE669X01026", "listing_date": "2024-05-15", "issue_price": 920.0, "lot_size": 16, "issue_type": "IPO"},
    {"symbol": "AADHARHFC", "company_name": "Aadhar Housing Finance Limited", "isin": "INE883F01010", "listing_date": "2024-05-15", "issue_price": 315.0, "lot_size": 47, "issue_type": "IPO"},
    {"symbol": "INDEGENE", "company_name": "Indegene Limited", "isin": "INE065X01017", "listing_date": "2024-05-13", "issue_price": 452.0, "lot_size": 33, "issue_type": "IPO"},
    {"symbol": "BHARTIHEXA", "company_name": "Bharti Hexacom Limited", "isin": "INE343G01021", "listing_date": "2024-04-12", "issue_price": 570.0, "lot_size": 26, "issue_type": "IPO"},
    {"symbol": "MEDIASSIST", "company_name": "Medi Assist Healthcare Services Limited", "isin": "INE456Z01021", "listing_date": "2024-01-23", "issue_price": 418.0, "lot_size": 35, "issue_type": "IPO"},
    {"symbol": "JYOTICNC", "company_name": "Jyoti CNC Automation Limited", "isin": "INE980O01024", "listing_date": "2024-01-16", "issue_price": 331.0, "lot_size": 45, "issue_type": "IPO"},

    # ── 2023 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "AZAD", "company_name": "Azad Engineering Limited", "isin": "INE02IJ01035", "listing_date": "2023-12-28", "issue_price": 524.0, "lot_size": 28, "issue_type": "IPO"},
    {"symbol": "INOXINDIA", "company_name": "INOX India Limited", "isin": "INE616I01014", "listing_date": "2023-12-21", "issue_price": 660.0, "lot_size": 22, "issue_type": "IPO"},
    {"symbol": "DOMS", "company_name": "DOMS Industries Limited", "isin": "INE321T01012", "listing_date": "2023-12-20", "issue_price": 790.0, "lot_size": 18, "issue_type": "IPO"},
    {"symbol": "TATATECH", "company_name": "Tata Technologies Limited", "isin": "INE142M01025", "listing_date": "2023-11-30", "issue_price": 500.0, "lot_size": 30, "issue_type": "IPO"},
    {"symbol": "IREDA", "company_name": "Indian Renewable Energy Dev Agency Ltd", "isin": "INE202E01016", "listing_date": "2023-11-29", "issue_price": 32.0, "lot_size": 460, "issue_type": "IPO"},
    {"symbol": "PROTEAN", "company_name": "Protean eGov Technologies Limited", "isin": "INE004A01022", "listing_date": "2023-11-13", "issue_price": 792.0, "lot_size": 18, "issue_type": "IPO"},
    {"symbol": "HONASA", "company_name": "Honasa Consumer Limited", "isin": "INE0J5401028", "listing_date": "2023-11-07", "issue_price": 324.0, "lot_size": 46, "issue_type": "IPO"},
    {"symbol": "CELLOWORLD", "company_name": "Cello World Limited", "isin": "INE0LKG01010", "listing_date": "2023-11-06", "issue_price": 648.0, "lot_size": 23, "issue_type": "IPO"},
    {"symbol": "JSWINFRA", "company_name": "JSW Infrastructure Limited", "isin": "INE880J01026", "listing_date": "2023-10-03", "issue_price": 119.0, "lot_size": 126, "issue_type": "IPO"},
    {"symbol": "RRKABEL", "company_name": "R R Kabel Limited", "isin": "INE777K01022", "listing_date": "2023-09-20", "issue_price": 1035.0, "lot_size": 14, "issue_type": "IPO"},
    {"symbol": "CONCORDBIO", "company_name": "Concord Biotech Limited", "isin": "INE338H01029", "listing_date": "2023-08-18", "issue_price": 741.0, "lot_size": 20, "issue_type": "IPO"},
    {"symbol": "NETWEB", "company_name": "Netweb Technologies India Limited", "isin": "INE0NT901020", "listing_date": "2023-07-27", "issue_price": 500.0, "lot_size": 30, "issue_type": "IPO"},
    {"symbol": "SENCO", "company_name": "Senco Gold Limited", "isin": "INE602W01019", "listing_date": "2023-07-14", "issue_price": 317.0, "lot_size": 47, "issue_type": "IPO"},
    {"symbol": "CYIENTDLM", "company_name": "Cyient DLM Limited", "isin": "INE055S01018", "listing_date": "2023-07-10", "issue_price": 265.0, "lot_size": 56, "issue_type": "IPO"},
    {"symbol": "IDEAFORGE", "company_name": "ideaForge Technology Limited", "isin": "INE349Y01013", "listing_date": "2023-07-07", "issue_price": 672.0, "lot_size": 22, "issue_type": "IPO"},
    {"symbol": "MANKIND", "company_name": "Mankind Pharma Limited", "isin": "INE634S01028", "listing_date": "2023-05-09", "issue_price": 1080.0, "lot_size": 13, "issue_type": "IPO"},

    # ── 2022 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "KFINTECH", "company_name": "KFin Technologies Limited", "isin": "INE138Y01010", "listing_date": "2022-12-29", "issue_price": 366.0, "lot_size": 40, "issue_type": "IPO"},
    {"symbol": "SULA", "company_name": "Sula Vineyards Limited", "isin": "INE142Q01026", "listing_date": "2022-12-22", "issue_price": 357.0, "lot_size": 42, "issue_type": "IPO"},
    {"symbol": "KAYNES", "company_name": "Kaynes Technology India Limited", "isin": "INE918Z01012", "listing_date": "2022-11-22", "issue_price": 587.0, "lot_size": 25, "issue_type": "IPO"},
    {"symbol": "BIKAJI", "company_name": "Bikaji Foods International Limited", "isin": "INE00E101023", "listing_date": "2022-11-16", "issue_price": 300.0, "lot_size": 50, "issue_type": "IPO"},
    {"symbol": "SYRMA", "company_name": "Syrma SGS Technology Limited", "isin": "INE0DYJ01015", "listing_date": "2022-08-26", "issue_price": 220.0, "lot_size": 68, "issue_type": "IPO"},
    {"symbol": "AETHER", "company_name": "Aether Industries Limited", "isin": "INE0BWX01014", "listing_date": "2022-06-03", "issue_price": 642.0, "lot_size": 23, "issue_type": "IPO"},
    {"symbol": "DELHIVERY", "company_name": "Delhivery Limited", "isin": "INE148O01028", "listing_date": "2022-05-24", "issue_price": 487.0, "lot_size": 30, "issue_type": "IPO"},
    {"symbol": "LICI", "company_name": "Life Insurance Corporation of India", "isin": "INE0J1Y01017", "listing_date": "2022-05-17", "issue_price": 949.0, "lot_size": 15, "issue_type": "IPO"},
    {"symbol": "RAINBOW", "company_name": "Rainbow Children's Medicare Limited", "isin": "INE961H01019", "listing_date": "2022-05-10", "issue_price": 542.0, "lot_size": 27, "issue_type": "IPO"},
    {"symbol": "CAMPUS", "company_name": "Campus Activewear Limited", "isin": "INE278Y01022", "listing_date": "2022-05-09", "issue_price": 292.0, "lot_size": 51, "issue_type": "IPO"},
    {"symbol": "MANYAVAR", "company_name": "Vedant Fashions Limited", "isin": "INE825V01034", "listing_date": "2022-02-16", "issue_price": 866.0, "lot_size": 17, "issue_type": "IPO"},
    {"symbol": "AWL", "company_name": "Adani Wilmar Limited", "isin": "INE699H01017", "listing_date": "2022-02-08", "issue_price": 230.0, "lot_size": 65, "issue_type": "IPO"},

    # ── 2021 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "DATAPATTNS", "company_name": "Data Patterns (India) Limited", "isin": "INE610X01010", "listing_date": "2021-12-24", "issue_price": 585.0, "lot_size": 25, "issue_type": "IPO"},
    {"symbol": "MEDPLUS", "company_name": "Medplus Health Services Limited", "isin": "INE804L01022", "listing_date": "2021-12-23", "issue_price": 796.0, "lot_size": 18, "issue_type": "IPO"},
    {"symbol": "METROBRAND", "company_name": "Metro Brands Limited", "isin": "INE312S01016", "listing_date": "2021-12-22", "issue_price": 500.0, "lot_size": 30, "issue_type": "IPO"},
    {"symbol": "STARHEALTH", "company_name": "Star Health and Allied Insurance Co Ltd", "isin": "INE575P01011", "listing_date": "2021-12-10", "issue_price": 900.0, "lot_size": 16, "issue_type": "IPO"},
    {"symbol": "PAYTM", "company_name": "One 97 Communications Limited", "isin": "INE982J01020", "listing_date": "2021-11-18", "issue_price": 2150.0, "lot_size": 6, "issue_type": "IPO"},
    {"symbol": "SAPPHIRE", "company_name": "Sapphire Foods India Limited", "isin": "INE806T01012", "listing_date": "2021-11-18", "issue_price": 1180.0, "lot_size": 12, "issue_type": "IPO"},
    {"symbol": "POLICYBZR", "company_name": "PB Fintech Limited", "isin": "INE417T01026", "listing_date": "2021-11-15", "issue_price": 980.0, "lot_size": 15, "issue_type": "IPO"},
    {"symbol": "NYKAA", "company_name": "FSN E-Commerce Ventures Limited", "isin": "INE388Y01029", "listing_date": "2021-11-10", "issue_price": 1125.0, "lot_size": 12, "issue_type": "IPO"},
    {"symbol": "DEVYANI", "company_name": "Devyani International Limited", "isin": "INE872J01023", "listing_date": "2021-08-16", "issue_price": 90.0, "lot_size": 165, "issue_type": "IPO"},
    {"symbol": "ZOMATO", "company_name": "Zomato Limited", "isin": "INE758T01015", "listing_date": "2021-07-23", "issue_price": 76.0, "lot_size": 195, "issue_type": "IPO"},
    {"symbol": "CLEAN", "company_name": "Clean Science and Technology Limited", "isin": "INE227W01023", "listing_date": "2021-07-19", "issue_price": 900.0, "lot_size": 16, "issue_type": "IPO"},
    {"symbol": "GRINFRA", "company_name": "G R Infraprojects Limited", "isin": "INE201P01022", "listing_date": "2021-07-19", "issue_price": 837.0, "lot_size": 17, "issue_type": "IPO"},
    {"symbol": "KIMS", "company_name": "Krishna Institute of Medical Sciences Ltd", "isin": "INE967H01017", "listing_date": "2021-06-28", "issue_price": 825.0, "lot_size": 18, "issue_type": "IPO"},
    {"symbol": "LODHA", "company_name": "Macrotech Developers Limited", "isin": "INE670K01029", "listing_date": "2021-04-19", "issue_price": 486.0, "lot_size": 30, "issue_type": "IPO"},
    {"symbol": "NAZARA", "company_name": "Nazara Technologies Limited", "isin": "INE418L01021", "listing_date": "2021-03-30", "issue_price": 1101.0, "lot_size": 13, "issue_type": "IPO"},
    {"symbol": "KALYANKJIL", "company_name": "Kalyan Jewellers India Limited", "isin": "INE303R01014", "listing_date": "2021-03-26", "issue_price": 87.0, "lot_size": 172, "issue_type": "IPO"},
    {"symbol": "MTARTECH", "company_name": "MTAR Technologies Limited", "isin": "INE864I01014", "listing_date": "2021-03-15", "issue_price": 575.0, "lot_size": 26, "issue_type": "IPO"},
    {"symbol": "RAILTEL", "company_name": "RailTel Corporation of India Limited", "isin": "INE735N01015", "listing_date": "2021-02-26", "issue_price": 94.0, "lot_size": 155, "issue_type": "IPO"},
    {"symbol": "HOMEFIRST", "company_name": "Home First Finance Company India Ltd", "isin": "INE481N01025", "listing_date": "2021-02-03", "issue_price": 518.0, "lot_size": 28, "issue_type": "IPO"},
    {"symbol": "INDIGOPNTS", "company_name": "Indigo Paints Limited", "isin": "INE09VQ01012", "listing_date": "2021-02-02", "issue_price": 1490.0, "lot_size": 10, "issue_type": "IPO"},
    {"symbol": "IRFC", "company_name": "Indian Railway Finance Corporation Ltd", "isin": "INE053F01010", "listing_date": "2021-01-29", "issue_price": 26.0, "lot_size": 575, "issue_type": "IPO"},

    # ── 2020 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "BECTORFOOD", "company_name": "Mrs. Bectors Food Specialities Ltd", "isin": "INE495P01012", "listing_date": "2020-12-24", "issue_price": 288.0, "lot_size": 50, "issue_type": "IPO"},
    {"symbol": "RBA", "company_name": "Restaurant Brands Asia Limited", "isin": "INE07T201019", "listing_date": "2020-12-14", "issue_price": 60.0, "lot_size": 250, "issue_type": "IPO"},
    {"symbol": "GLAND", "company_name": "Gland Pharma Limited", "isin": "INE068V01023", "listing_date": "2020-11-20", "issue_price": 1500.0, "lot_size": 10, "issue_type": "IPO"},
    {"symbol": "MAZDOCK", "company_name": "Mazagon Dock Shipbuilders Limited", "isin": "INE249Z01012", "listing_date": "2020-10-12", "issue_price": 145.0, "lot_size": 103, "issue_type": "IPO"},
    {"symbol": "UTIAMC", "company_name": "UTI Asset Management Company Limited", "isin": "INE094J01016", "listing_date": "2020-10-12", "issue_price": 554.0, "lot_size": 27, "issue_type": "IPO"},
    {"symbol": "ANGELONE", "company_name": "Angel One Limited", "isin": "INE732I01013", "listing_date": "2020-10-05", "issue_price": 306.0, "lot_size": 49, "issue_type": "IPO"},
    {"symbol": "CAMS", "company_name": "Computer Age Management Services Ltd", "isin": "INE596I01012", "listing_date": "2020-10-01", "issue_price": 1230.0, "lot_size": 12, "issue_type": "IPO"},
    {"symbol": "CHEMCON", "company_name": "Chemcon Speciality Chemicals Limited", "isin": "INE03CW01021", "listing_date": "2020-10-01", "issue_price": 340.0, "lot_size": 44, "issue_type": "IPO"},
    {"symbol": "ROUTE", "company_name": "Route Mobile Limited", "isin": "INE450U01017", "listing_date": "2020-09-21", "issue_price": 350.0, "lot_size": 40, "issue_type": "IPO"},
    {"symbol": "HAPPIESTMINDS", "company_name": "Happiest Minds Technologies Limited", "isin": "INE419U01012", "listing_date": "2020-09-17", "issue_price": 166.0, "lot_size": 90, "issue_type": "IPO"},
    {"symbol": "ROSSARI", "company_name": "Rossari Biotech Limited", "isin": "INE02A801020", "listing_date": "2020-07-23", "issue_price": 425.0, "lot_size": 35, "issue_type": "IPO"},
    {"symbol": "SBICARD", "company_name": "SBI Cards and Payment Services Limited", "isin": "INE018E01016", "listing_date": "2020-03-16", "issue_price": 755.0, "lot_size": 19, "issue_type": "IPO"},

    # ── 2019 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "UJJIVANSFB", "company_name": "Ujjivan Small Finance Bank Limited", "isin": "INE551W01018", "listing_date": "2019-12-12", "issue_price": 37.0, "lot_size": 400, "issue_type": "IPO"},
    {"symbol": "CSBBANK", "company_name": "CSB Bank Limited", "isin": "INE679A01013", "listing_date": "2019-12-04", "issue_price": 195.0, "lot_size": 75, "issue_type": "IPO"},
    {"symbol": "IRCTC", "company_name": "Indian Railway Catering and Tourism Corp", "isin": "INE335Y01020", "listing_date": "2019-10-14", "issue_price": 320.0, "lot_size": 40, "issue_type": "IPO"},
    {"symbol": "INDIAMART", "company_name": "IndiaMART InterMESH Limited", "isin": "INE933S01016", "listing_date": "2019-07-04", "issue_price": 973.0, "lot_size": 15, "issue_type": "IPO"},
    {"symbol": "POLYCAB", "company_name": "Polycab India Limited", "isin": "INE455K01017", "listing_date": "2019-04-16", "issue_price": 538.0, "lot_size": 27, "issue_type": "IPO"},
    {"symbol": "METROPOLIS", "company_name": "Metropolis Healthcare Limited", "isin": "INE112L01020", "listing_date": "2019-04-15", "issue_price": 880.0, "lot_size": 17, "issue_type": "IPO"},
    {"symbol": "RVNL", "company_name": "Rail Vikas Nigam Limited", "isin": "INE415G01027", "listing_date": "2019-04-11", "issue_price": 19.0, "lot_size": 775, "issue_type": "IPO"},

    # ── 2018 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "HDFCAMC", "company_name": "HDFC Asset Management Company Limited", "isin": "INE127D01025", "listing_date": "2018-08-06", "issue_price": 1100.0, "lot_size": 13, "issue_type": "IPO"},
    {"symbol": "FINEORG", "company_name": "Fine Organic Industries Limited", "isin": "INE686Y01026", "listing_date": "2018-07-02", "issue_price": 783.0, "lot_size": 19, "issue_type": "IPO"},
    {"symbol": "ISEC", "company_name": "ICICI Securities Limited", "isin": "INE763G01038", "listing_date": "2018-04-04", "issue_price": 520.0, "lot_size": 28, "issue_type": "IPO"},
    {"symbol": "HAL", "company_name": "Hindustan Aeronautics Limited", "isin": "INE066F01020", "listing_date": "2018-03-28", "issue_price": 1215.0, "lot_size": 12, "issue_type": "IPO"},
    {"symbol": "BANDHANBNK", "company_name": "Bandhan Bank Limited", "isin": "INE545U01014", "listing_date": "2018-03-27", "issue_price": 375.0, "lot_size": 40, "issue_type": "IPO"},

    # ── 2017 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "HDFCLIFE", "company_name": "HDFC Life Insurance Company Limited", "isin": "INE795G01014", "listing_date": "2017-11-17", "issue_price": 290.0, "lot_size": 50, "issue_type": "IPO"},
    {"symbol": "NIACL", "company_name": "The New India Assurance Company Limited", "isin": "INE470Y01017", "listing_date": "2017-11-13", "issue_price": 800.0, "lot_size": 18, "issue_type": "IPO"},
    {"symbol": "GICRE", "company_name": "General Insurance Corporation of India", "isin": "INE481Y01014", "listing_date": "2017-10-25", "issue_price": 912.0, "lot_size": 16, "issue_type": "IPO"},
    {"symbol": "SBILIFE", "company_name": "SBI Life Insurance Company Limited", "isin": "INE123W01016", "listing_date": "2017-10-03", "issue_price": 700.0, "lot_size": 21, "issue_type": "IPO"},
    {"symbol": "ICICIGI", "company_name": "ICICI Lombard General Insurance Co Ltd", "isin": "INE765G01017", "listing_date": "2017-09-27", "issue_price": 661.0, "lot_size": 22, "issue_type": "IPO"},
    {"symbol": "DIXON", "company_name": "Dixon Technologies (India) Limited", "isin": "INE935N01020", "listing_date": "2017-09-18", "issue_price": 1766.0, "lot_size": 8, "issue_type": "IPO"},
    {"symbol": "AUBANK", "company_name": "AU Small Finance Bank Limited", "isin": "INE949L01017", "listing_date": "2017-07-10", "issue_price": 358.0, "lot_size": 41, "issue_type": "IPO"},
    {"symbol": "CDSL", "company_name": "Central Depository Services (India) Ltd", "isin": "INE736A01011", "listing_date": "2017-06-30", "issue_price": 149.0, "lot_size": 100, "issue_type": "IPO"},
    {"symbol": "ERIS", "company_name": "Eris Lifesciences Limited", "isin": "INE406M01024", "listing_date": "2017-06-29", "issue_price": 603.0, "lot_size": 24, "issue_type": "IPO"},
    {"symbol": "DMART", "company_name": "Avenue Supermarts Limited", "isin": "INE192R01011", "listing_date": "2017-03-21", "issue_price": 299.0, "lot_size": 50, "issue_type": "IPO"},

    # ── 2016 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "PNBHOUSING", "company_name": "PNB Housing Finance Limited", "isin": "INE572E01012", "listing_date": "2016-11-07", "issue_price": 775.0, "lot_size": 19, "issue_type": "IPO"},
    {"symbol": "ICICIPRULI", "company_name": "ICICI Prudential Life Insurance Co Ltd", "isin": "INE726G01019", "listing_date": "2016-09-29", "issue_price": 334.0, "lot_size": 44, "issue_type": "IPO"},
    {"symbol": "RBLBANK", "company_name": "RBL Bank Limited", "isin": "INE976G01028", "listing_date": "2016-08-31", "issue_price": 225.0, "lot_size": 65, "issue_type": "IPO"},
    {"symbol": "QUESS", "company_name": "Quess Corp Limited", "isin": "INE615P01015", "listing_date": "2016-07-12", "issue_price": 317.0, "lot_size": 45, "issue_type": "IPO"},
    {"symbol": "MGL", "company_name": "Mahanagar Gas Limited", "isin": "INE002S01010", "listing_date": "2016-07-01", "issue_price": 421.0, "lot_size": 35, "issue_type": "IPO"},
    {"symbol": "TEAMLEASE", "company_name": "TeamLease Services Limited", "isin": "INE985S01024", "listing_date": "2016-02-12", "issue_price": 850.0, "lot_size": 15, "issue_type": "IPO"},

    # ── 2015 IPOs ─────────────────────────────────────────────────────────────
    {"symbol": "ALKEM", "company_name": "Alkem Laboratories Limited", "isin": "INE540L01014", "listing_date": "2015-12-23", "issue_price": 1050.0, "lot_size": 10, "issue_type": "IPO"},
    {"symbol": "INDIGO", "company_name": "InterGlobe Aviation Limited", "isin": "INE646L01027", "listing_date": "2015-11-10", "issue_price": 765.0, "lot_size": 15, "issue_type": "IPO"},
    {"symbol": "SYNGENE", "company_name": "Syngene International Limited", "isin": "INE398R01022", "listing_date": "2015-08-11", "issue_price": 250.0, "lot_size": 60, "issue_type": "IPO"},
]


def _resolve_isin_from_db(symbol: str, db) -> Optional[str]:
    """Helper to resolve ISIN from nse_equity_master or scrip_master_cache."""
    if not symbol:
        return None
    try:
        # Check nse_equity_master first
        row = db.execute(
            text("SELECT isin FROM nse_equity_master WHERE symbol = :sym AND isin IS NOT NULL LIMIT 1"),
            {"sym": symbol}
        ).fetchone()
        if row and row[0]:
            return row[0].strip()

        # Check scrip_master_cache
        row2 = db.execute(
            text("SELECT isin FROM scrip_master_cache WHERE (name = :sym OR symbol_root = :sym) AND isin IS NOT NULL LIMIT 1"),
            {"sym": symbol}
        ).fetchone()
        if row2 and row2[0]:
            return row2[0].strip()
    except Exception:
        pass
    return None


def fetch_nse_ipos() -> List[Dict[str, Any]]:
    """
    Query NSE API for past IPO listings.
    Falls back gracefully if NSE is unreachable.
    """
    try:
        from backend.services.nse_data_service import _get_session
        session = _get_session()
        url = "https://www.nseindia.com/api/all-ipo?status=past"
        resp = session.get(url, timeout=12)
        if resp.status_code == 200:
            data = resp.json()
            items = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            parsed = []
            for item in items:
                sym = str(item.get("symbol") or "").strip().upper()
                cname = str(item.get("companyName") or item.get("company_name") or sym).strip()
                ldate_raw = item.get("listingDate") or item.get("listing_date") or ""
                iprice_raw = item.get("issuePrice") or item.get("issue_price") or 0.0

                # Normalise date
                ldate = ""
                if ldate_raw:
                    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                        try:
                            ldate = datetime.strptime(str(ldate_raw).strip(), fmt).strftime("%Y-%m-%d")
                            break
                        except Exception:
                            continue

                try:
                    iprice = float(str(iprice_raw).replace(",", "").strip() or 0)
                except Exception:
                    iprice = 0.0

                if sym and ldate:
                    parsed.append({
                        "symbol": sym,
                        "company_name": cname,
                        "listing_date": ldate,
                        "issue_price": iprice,
                        "lot_size": int(item.get("lotSize") or item.get("lot_size") or 1),
                        "issue_type": "IPO",
                    })
            if parsed:
                return parsed
    except Exception as e:
        logger.warning(f"Could not fetch online NSE IPOs: {e}")
    return []


_CURRENT_IPOS_CACHE: List[Dict[str, Any]] = []
_CURRENT_IPOS_CACHE_TIME: float = 0.0
_CURRENT_IPOS_CACHE_TTL: float = 900.0  # 15 minutes cache


def fetch_current_and_upcoming_ipos(force_refresh: bool = False) -> List[Dict[str, Any]]:
    """
    Fetch current, open, and upcoming IPO issues directly from NSE's live feed.
    Caches results in memory for 15 minutes to guarantee fast page loads.
    """
    global _CURRENT_IPOS_CACHE, _CURRENT_IPOS_CACHE_TIME
    now = time.time()
    if not force_refresh and _CURRENT_IPOS_CACHE and (now - _CURRENT_IPOS_CACHE_TIME) < _CURRENT_IPOS_CACHE_TTL:
        return _CURRENT_IPOS_CACHE

    try:
        from backend.services.nse_data_service import _get_session
        session = _get_session()
        url = "https://www.nseindia.com/api/ipo-current-issue"
        resp = session.get(url, timeout=12)
        if resp.status_code == 200:
            data = resp.json()
            items = data if isinstance(data, list) else data.get("data", [])
            parsed = []
            today = datetime.now().date()

            def _parse_d(d_str):
                for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                    try:
                        return datetime.strptime(str(d_str).strip(), fmt).date()
                    except Exception:
                        pass
                return None

            for it in items:
                sym = str(it.get("symbol") or "").strip().upper()
                cname = str(it.get("companyName") or it.get("company_name") or sym).strip()
                s_date_str = str(it.get("issueStartDate") or "").strip()
                e_date_str = str(it.get("issueEndDate") or "").strip()
                s_dt = _parse_d(s_date_str)
                e_dt = _parse_d(e_date_str)

                # Determine status and days remaining
                status_key = "OPEN"
                status_label = "🟢 Open Now"
                days_info = "Open for bidding"

                if s_dt and s_dt > today:
                    status_key = "UPCOMING"
                    status_label = "⏳ Upcoming"
                    diff = (s_dt - today).days
                    days_info = f"Starts in {diff} day(s)"
                elif e_dt and e_dt < today:
                    status_key = "CLOSED"
                    status_label = "⚪ Closed"
                    days_info = "Bidding closed"
                elif e_dt:
                    diff = (e_dt - today).days
                    if diff == 0:
                        status_key = "OPEN"
                        status_label = "🚨 Closes Today"
                        days_info = "Last day to bid!"
                    else:
                        status_key = "OPEN"
                        status_label = "🟢 Open Now"
                        days_info = f"Closes in {diff} day(s)"

                # Parse subscription times
                sub_val = 0.0
                try:
                    sub_raw = it.get("noOfTime") or 0.0
                    sub_val = round(float(sub_raw), 2)
                except Exception:
                    sub_val = 0.0

                # Parse shares offered / bid
                def _to_int(val):
                    try:
                        return int(float(str(val).replace(",", "").strip() or 0))
                    except Exception:
                        return 0

                sh_offered = _to_int(it.get("noOfSharesOffered") or it.get("issueSize"))
                sh_bid = _to_int(it.get("noOfsharesBid"))

                series = str(it.get("series") or "EQ").strip().upper()
                is_bse = str(it.get("isBse") or "0").strip() == "1"

                parsed.append({
                    "symbol": sym,
                    "company_name": cname,
                    "series": "SME" if series == "SME" else "Mainboard",
                    "series_raw": series,
                    "exchange": "BSE" if is_bse else "NSE",
                    "issue_start_date": s_date_str,
                    "issue_end_date": e_date_str,
                    "start_date_iso": s_dt.isoformat() if s_dt else "",
                    "end_date_iso": e_dt.isoformat() if e_dt else "",
                    "price_range": str(it.get("issuePrice") or "—").strip(),
                    "status_key": status_key,
                    "status_label": status_label,
                    "days_info": days_info,
                    "subscription_times": sub_val,
                    "subscription_display": f"{sub_val:.2f}x" if sub_val > 0 else "—",
                    "shares_offered": sh_offered,
                    "shares_bid": sh_bid,
                })

            if parsed:
                # Sort: OPEN first (by closest end date), then UPCOMING (by closest start date), then CLOSED
                def _sort_key(x):
                    order = {"OPEN": 0, "UPCOMING": 1, "CLOSED": 2}.get(x["status_key"], 3)
                    date_val = x["end_date_iso"] if x["status_key"] == "OPEN" else x["start_date_iso"]
                    return (order, date_val or "9999")

                parsed.sort(key=_sort_key)
                _CURRENT_IPOS_CACHE = parsed
                _CURRENT_IPOS_CACHE_TIME = now
                return parsed
    except Exception as e:
        logger.warning(f"Could not fetch current/upcoming NSE IPOs: {e}")

    return _CURRENT_IPOS_CACHE or []


def fetch_ipo_bid_details(symbol: str) -> Dict[str, Any]:
    """
    Fetch granular bidding breakdown for a specific IPO from NSE.
    Categories: QIB, NII, RII, Employee, Total
    """
    if not symbol:
        return {}
    try:
        from backend.services.nse_data_service import _get_session
        session = _get_session()
        url = f"https://www.nseindia.com/api/ipo-detail?symbol={symbol.strip().upper()}"
        resp = session.get(url, timeout=10)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        logger.warning(f"Could not fetch bid details for {symbol}: {e}")
    return {}


def fetch_and_upsert_ipo_master() -> Dict[str, Any]:
    """
    Main ingestion function run by daily_startup.py.
    1. Fetches recent IPOs from NSE.
    2. Combines with seed IPOs.
    3. Resolves ISINs.
    4. Upserts into ipo_master table.
    """
    try:
        from backend.database import SessionLocal
    except ImportError:
        from database import SessionLocal
    db = SessionLocal()
    inserted = 0
    updated = 0
    total = 0

    try:
        online_ipos = fetch_nse_ipos()
        all_candidates = online_ipos + SEED_IPOS
        seen_symbols = set()

        for ipo in all_candidates:
            sym = ipo["symbol"].strip().upper()
            if not sym or sym in seen_symbols:
                continue
            seen_symbols.add(sym)

            isin = ipo.get("isin") or _resolve_isin_from_db(sym, db)
            cname = ipo.get("company_name") or sym
            ldate = ipo.get("listing_date") or ""
            iprice = float(ipo.get("issue_price") or 0.0)
            lotsize = int(ipo.get("lot_size") or 1)
            itype = ipo.get("issue_type") or "IPO"

            if not ldate:
                continue

            # Upsert into ipo_master
            res = db.execute(
                text("""
                    INSERT INTO ipo_master (symbol, company_name, isin, series, listing_date, issue_price, issue_type, lot_size)
                    VALUES (:sym, :comp, :isin, 'EQ', :ldate, :ipx, :itype, :lot)
                    ON DUPLICATE KEY UPDATE
                        company_name = VALUES(company_name),
                        isin         = COALESCE(VALUES(isin), isin),
                        listing_date = VALUES(listing_date),
                        issue_price  = VALUES(issue_price),
                        lot_size     = VALUES(lot_size)
                """),
                {
                    "sym": sym,
                    "comp": cname,
                    "isin": isin,
                    "ldate": ldate,
                    "ipx": iprice,
                    "itype": itype,
                    "lot": lotsize,
                }
            )
            # rowcount is 1 on insert, 2 on update (in MySQL), 0 on no-op
            if res.rowcount == 1:
                inserted += 1
            elif res.rowcount >= 2:
                updated += 1
            total += 1

        db.commit()
        return {
            "status": "success",
            "total": total,
            "inserted": inserted,
            "updated": updated,
        }
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to upsert ipo_master: {e}", exc_info=True)
        return {"status": "error", "error": str(e), "total": 0, "inserted": 0, "updated": 0}
    finally:
        db.close()


def find_ipo_match(symbol: str, isin: Optional[str] = None, db=None) -> Optional[Dict[str, Any]]:
    """
    Checks if a symbol or ISIN belongs to an IPO listing in ipo_master.
    Returns IPO details dictionary or None.
    """
    close_db = False
    if db is None:
        try:
            from backend.database import SessionLocal
        except ImportError:
            from database import SessionLocal
        db = SessionLocal()
        close_db = True

    try:
        clean_sym = symbol.strip().upper() if symbol else ""
        clean_isin = isin.strip().upper() if isin else ""

        query = "SELECT symbol, company_name, isin, listing_date, issue_price, lot_size, issue_type FROM ipo_master WHERE "
        clauses = []
        params = {}

        if clean_sym:
            clauses.append("symbol = :sym")
            params["sym"] = clean_sym
        if clean_isin:
            clauses.append("isin = :isin")
            params["isin"] = clean_isin

        if not clauses:
            return None

        query += " OR ".join(clauses) + " LIMIT 1"
        row = db.execute(text(query), params).fetchone()
        if row:
            return {
                "symbol": row.symbol,
                "company_name": row.company_name,
                "isin": row.isin,
                "listing_date": row.listing_date,
                "issue_price": float(row.issue_price or 0.0),
                "lot_size": int(row.lot_size or 1),
                "issue_type": row.issue_type,
            }
        return None
    except Exception as e:
        logger.warning(f"Error querying ipo_master for {symbol}/{isin}: {e}")
        return None
    finally:
        if close_db:
            db.close()


def search_ipos(query: str = "", limit: int = 100, offset: int = 0, db=None) -> List[Dict[str, Any]]:
    """
    Search IPO master table by symbol, company name, or ISIN.
    If query is empty, returns the latest listings sorted by listing_date DESC.
    """
    close_db = False
    if db is None:
        try:
            from backend.database import SessionLocal
        except ImportError:
            from database import SessionLocal
        db = SessionLocal()
        close_db = True

    try:
        sql = "SELECT id, symbol, company_name, isin, series, listing_date, issue_price, lot_size, issue_type FROM ipo_master"
        params = {}
        q = (query or "").strip()
        if q:
            sql += " WHERE symbol LIKE :q OR company_name LIKE :qc OR isin LIKE :q"
            params["q"] = f"%{q.upper()}%"
            params["qc"] = f"%{q}%"

        sql += " ORDER BY listing_date DESC LIMIT :lim OFFSET :off"
        params["lim"] = max(1, min(limit, 500))
        params["off"] = max(0, offset)

        rows = db.execute(text(sql), params).fetchall()
        result = []
        for r in rows:
            result.append({
                "id": r.id,
                "symbol": r.symbol,
                "company_name": r.company_name,
                "isin": r.isin or "",
                "series": r.series or "EQ",
                "listing_date": r.listing_date or "",
                "issue_price": float(r.issue_price or 0.0),
                "lot_size": int(r.lot_size or 1),
                "issue_type": r.issue_type or "IPO",
            })
        return result
    except Exception as e:
        logger.error(f"Error searching ipo_master: {e}", exc_info=True)
        return []
    finally:
        if close_db:
            db.close()


def get_ipo_count(query: str = "", db=None) -> int:
    """Return total count of matching IPO records."""
    close_db = False
    if db is None:
        try:
            from backend.database import SessionLocal
        except ImportError:
            from database import SessionLocal
        db = SessionLocal()
        close_db = True

    try:
        sql = "SELECT COUNT(*) FROM ipo_master"
        params = {}
        q = (query or "").strip()
        if q:
            sql += " WHERE symbol LIKE :q OR company_name LIKE :qc OR isin LIKE :q"
            params["q"] = f"%{q.upper()}%"
            params["qc"] = f"%{q}%"
        cnt = db.execute(text(sql), params).scalar()
        return cnt or 0
    except Exception as e:
        logger.error(f"Error counting ipo_master: {e}", exc_info=True)
        return 0
    finally:
        if close_db:
            db.close()


def upsert_single_ipo(data: Dict[str, Any], db=None) -> Dict[str, Any]:
    """
    Manually insert or update a single IPO listing in ipo_master.
    """
    close_db = False
    if db is None:
        try:
            from backend.database import SessionLocal
        except ImportError:
            from database import SessionLocal
        db = SessionLocal()
        close_db = True

    try:
        sym = str(data.get("symbol") or "").strip().upper()
        if not sym:
            return {"status": "error", "message": "Symbol is required"}

        cname = str(data.get("company_name") or sym).strip()
        raw_isin = str(data.get("isin") or "").strip().upper()
        isin = raw_isin if (raw_isin.startswith("IN") and len(raw_isin) == 12) else _resolve_isin_from_db(sym, db)
        if not isin and raw_isin:
            isin = raw_isin  # Allow custom/unlisted ISIN if user provided one

        ldate = str(data.get("listing_date") or "").strip()
        if not ldate:
            return {"status": "error", "message": "Listing Date (YYYY-MM-DD) is required"}

        try:
            iprice = float(data.get("issue_price") or 0.0)
        except (ValueError, TypeError):
            iprice = 0.0

        try:
            lotsize = int(data.get("lot_size") or 1)
        except (ValueError, TypeError):
            lotsize = 1

        itype = str(data.get("issue_type") or "IPO").strip().upper()

        db.execute(
            text("""
                INSERT INTO ipo_master (symbol, company_name, isin, series, listing_date, issue_price, issue_type, lot_size)
                VALUES (:sym, :comp, :isin, 'EQ', :ldate, :ipx, :itype, :lot)
                ON DUPLICATE KEY UPDATE
                    company_name = VALUES(company_name),
                    isin         = COALESCE(VALUES(isin), isin),
                    listing_date = VALUES(listing_date),
                    issue_price  = VALUES(issue_price),
                    issue_type   = VALUES(issue_type),
                    lot_size     = VALUES(lot_size)
            """),
            {
                "sym": sym,
                "comp": cname,
                "isin": isin,
                "ldate": ldate,
                "ipx": iprice,
                "itype": itype,
                "lot": lotsize,
            }
        )
        db.commit()
        return {
            "status": "success",
            "message": f"IPO listing for {sym} saved successfully",
            "symbol": sym,
            "isin": isin,
            "listing_date": ldate,
            "issue_price": iprice,
        }
    except Exception as e:
        if db:
            db.rollback()
        logger.error(f"Error upserting single IPO: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}
    finally:
        if close_db:
            db.close()

