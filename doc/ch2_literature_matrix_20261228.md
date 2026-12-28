# 第二章文獻比較矩陣與舊初稿盤點報告（2026-12-28）

## 一、舊初稿（`論文初稿_v20260628.docx`）盤點報告

### 1. 基本統計與各章字數

依 `draft_20260628_summary.md`，非空段落 **195** 段，內文 **11,387 字元**（含空白與標點，不含表格），表格 **1** 個（儲存格共 **492** 字元），偵測到參考文獻 **14** 段。下表保留摘要的分段方式。

| 區段 | 正文或獨立區段（字元） | 另列的章節簡介（字元） |
|---|---:|---:|
| 前言／未分章 | 23 | — |
| 第一章 緒論 | 2,538 | 84 |
| 第二章 文獻回顧 | **1,444** | 126 |
| 第三章 研究方法與系統架構 | 1,508 | 134 |
| 第四章 LSTM 水位預測模型實作與成效分析 | 1,834 | 121 |
| 第五章 水資源綜合風險指數與行政決策機制 | 1,403 | 141 |
| 第六章 結論與建議 | 141 | 137 |
| 參考文獻 | 1,753 | — |

第二章按章節統計僅 **1,444 字元**。摘要的「第二章現有內文」另標 **1,612 字元**，擷取範圍可見章節簡介與正文，也包含寫作提示。兩種統計的差額無法完全由簡介解釋，故分列，均不視為已完成的論文字數。

### 2. 既有第二章評估

**可直接沿用之基礎**

- 保留農業與工業競用水源的行政問題，以用水計畫、預警及調度串起決策流程。
- 保留經濟部預警流程圖的引文線索。原稿標示第 23 頁圖 3，重製前須核對版本與圖號。年度計畫本身不足以證明現行預警失效。
- 沿用 LSTM 分析歷史序列、LLM 判讀通報的分工，以及聖嬰與反聖嬰的研究問題。刪除對話式提示，將模型優勢改寫為可檢驗的比較。

**須依定案規格更新／擴充之處**

- **數值勘誤**。摘要列出三處 0.11% 片段，其中一處標為 2021/06/30。撤回據此推論「幾乎乾涸」及指定極端樣本的說法。回查原始蓄水量、有效容量、日期與百分比單位前，更正值為 [待補查]，不自行換算。
- **風險尺度**。舊稿以氣象係數修正為 0～10 分。定案採 **5×5＝1–25 分**，預測機率分為五級可能性 L，文本衝擊分為五級 I，兩者相乘。須交代分級門檻及同分異組合的處置，分數不可解讀為機率。
- **場域**。偵測到竹科 21 次，中科、南科各 0 次。由單一寶山第二水庫（寶二）案例擴為竹科／中科／南科，逐區核對水源、供水範圍與資料期間，避免把單庫蓄水率當成全區供水能力。
- **驗證與資料治理**。LLM 出現 19 次，未偵測到 5×5 或 6 道品質閘門。新增 LLM 雙模型盲測，以同一批通報匿名比對衝擊分級，記錄分歧及裁決。另列 6 道品質閘門的檢核規則、攔截量與處置紀錄，逐道名稱及門檻 [待補查]。

### 3. 既有參考文獻 14 筆逐項盤點

下列簡稱與年份照舊稿辨識，僅供比對。舊稿欄位不回填第二部分。

| 原序 | 舊稿條目 | 比對結果與待辦 |
|---:|---|---|
| 1 | 中文參考文獻 | 分類標題，排除 |
| 2 | 鐘藝方（2024）竹科碩論 | L19 同作者、題名、校年。舊列 DOI 待核 |
| 3 | 交通部中央氣象署（2025）113 年氣候年報 | L18 同題同涵蓋年，疑重複。核發行機關、出版年及版次 |
| 4 | 第十河川局（2017）暖化與水資源 | 未見同題，核電子報期別與網址 |
| 5 | 台灣自來水公司（2025）台灣水資源管理 | 未見同題，核網頁更新日 |
| 6 | 李明營等（2023）百年大旱 | L16 同 DOI，核卷期與完整頁碼 |
| 7 | 國科會（2025）口頭質詢答復 | L17 同發文字號，核附件表次 |
| 8 | 竹科管理局（無日期）水電資訊平台 | 未見同題，保留原取用日並核資料版本 |
| 9 | 水利署（2026）寶山第二水庫 | 未見同題，核容量定義與更新日 |
| 10 | 經濟部（2024）旱災災害防救業務計畫 | L12 同機關、題名與年份，核圖表頁次 |
| 11 | 英文參考文獻 | 分類標題，排除 |
| 12 | IPCC（2023）綜合報告 | L15 同 DOI，整冊與節錄按同一作品計 |
| 13 | Singh 等（2025）水文預測回顧 | L14 同 DOI，核第三作者署名差異與文章編號 |
| 14 | Abi Sen 等（2026）洪水預警 | L13 同 DOI，核期別 |

## 二、手邊 20 篇核心文獻完整清單（`L01`–`L20`）

四個主題共 **8＋3＋3＋6＝20 篇**，L01–L20 全部覆蓋。將治理與空間決策分列為 2.2、2.3，預測與文本整合順延至 2.4。篇數含學位論文、報告與公文。

書目僅據 `corpus_20_papers.json` 的摘錄、詮釋資料及 DOI 欄。檔案頁數不推算出版頁碼，民國年換算為西元年。期刊來源依序列刊名、卷（期）、頁碼或文章編號。保留原刊縮寫，未明欄位標 [待補查]，不從 DOI 反推期別。APA 第 7 版草稿以縮寫署名，報告及論文不套用期刊卷期。用途均為本論文的寫作建議。

### 2.1 氣候變遷、水文非平穩性與科學園區／半導體供水風險

#### L01｜全球半導體廠址

- **編號與檔案**　`L01`・`Climate change induced water stress and future semiconductor supply chain risk.pdf`（11 頁）
- **篇名**　Climate change induced water stress and future semiconductor supply chain risk
- **作者**　Lepawsky, J.　**年份**　2024　**來源**　*iScience, 27*([待補查]), 108791　**DOI**　10.1016/j.isci.2024.108791
- **核心重點**　研究比較不同情境下廠址在 2030、2040 年面臨的水壓力。作者估計約四成設施位於高或極高風險區。
- **對應與用途**　第 2.1 節，區分長期暴露與短期供水警報。
- **APA 第 7 版草稿**　Lepawsky, J. (2024). Climate change induced water stress and future semiconductor supply chain risk. *iScience, 27*([待補查]), 108791. https://doi.org/10.1016/j.isci.2024.108791

#### L03｜運算服務與資料中心

- **編號與檔案**　`L03`・`Not All Water Consumption Is Equal A Water Stress Weighted Metric for Sustainable Computing.pdf`（7 頁）
- **篇名**　Not All Water Consumption Is Equal: A Water Stress Weighted Metric for Sustainable Computing
- **作者**　Wu, Y., Hua, I., & Ding, Y.　**年份**　2025　**來源**　*SIGENERGY Energy Inform. Rev., 5*([待補查]), 84–90　**DOI**　[待補查]
- **核心重點**　作者依地點及時間調整用水影響的衡量方式。研究將此架構用於多個運算層級，包括大型語言模型服務與資料中心。
- **對應與用途**　第 2.1 節，解釋相同用水量在不同供水區的意義。
- **APA 第 7 版草稿**　Wu, Y., Hua, I., & Ding, Y. (2025). Not all water consumption is equal: A water stress weighted metric for sustainable computing. *SIGENERGY Energy Inform. Rev., 5*([待補查]), 84–90. [待補查]

#### L04｜89 個流域、140 座生產設施

- **編號與檔案**　`L04`・`Ripple Effects Water Risk and Resilience Across the Semiconductor Value Chain.pdf`（71 頁）
- **篇名**　Ripple Effects: Water Risk and Resilience Across the Semiconductor Value Chain
- **作者**　[待補查]　**年份**　2025　**來源**　全球洞察報告，出版機構 [待補查]　**DOI**　[待補查]
- **核心重點**　報告以全球半導體價值鏈為範圍，辨識水風險熱點。內文說明 SEMI 的 ERMR 工作小組推動此系列，正式署名仍待核。
- **對應與用途**　第 2.1 節，由全球熱點轉向三園區在地供水條件。
- **APA 第 7 版草稿**　*Ripple effects: Water risk and resilience across the semiconductor value chain*. (2025, September). [待補查]. [待補查]

#### L15｜全球氣候與永續發展

- **編號與檔案**　`L15`・`IPCC_AR6_SYR_LongerReport.pdf`（81 頁）
- **篇名**　Sections. In Climate Change 2023: Synthesis Report. Contribution of Working Groups I, II and III to the Sixth Assessment Report of the Intergovernmental Panel on Climate Change
- **作者**　IPCC　**年份**　2023　**來源**　IPCC，綜合報告節錄，頁 35–115　**DOI**　10.59327/IPCC/AR6-9789291691647
- **核心重點**　節錄以永續發展目標整理減緩選項的影響。圖說同時列出可能的協同效益與取捨。
- **對應與用途**　第 2.1 節，交代氣候治理背景，非平穩性另補專論。
- **APA 第 7 版草稿**　IPCC. (2023). Sections. In Core Writing Team, H. Lee, & J. Romero (Eds.), *Climate Change 2023: Synthesis Report. Contribution of Working Groups I, II and III to the Sixth Assessment Report of the Intergovernmental Panel on Climate Change* (pp. 35–115). IPCC. https://doi.org/10.59327/IPCC/AR6-9789291691647

#### L16｜臺灣 2020–2021 年大旱

- **編號與檔案**　`L16`・`大氣科學第51-2期.pdf`（28 頁）
- **篇名**　2020-2021 臺灣百年大旱原因分析
- **作者**　李明營、洪浩哲、許晃雄、王品翔　**年份**　2023　**來源**　*大氣科學*，卷期 [待補查]，30–[待補查]　**DOI**　10.53106/025400022023015101002
- **核心重點**　2020 年 6 月至 2021 年 5 月的雨量為 1910 年有紀錄以來最少。作者分季討論副熱帶高壓、反聖嬰與海溫等因素，指出少雨有多重成因。
- **對應與用途**　第 2.1 節，設計跨季枯水回測，避免以單一氣候因子歸因。
- **APA 第 7 版草稿**　李明營、洪浩哲、許晃雄、王品翔（2023）。2020-2021 臺灣百年大旱原因分析。*大氣科學*，卷期 [待補查]，30–[待補查]。https://doi.org/10.53106/025400022023015101002

#### L17｜臺灣各科學園區

- **編號與檔案**　`L17`・`新竹科學園區用水量.pdf`（9 頁）
- **篇名**　檢送本會對貴委員口頭質詢之答復1份，請查照。
- **作者**　國家科學及技術委員會　**年份**　2025　**來源**　國家科學及技術委員會，科會產字第1140045794號函，7 月 1 日　**DOI**　[待補查]
- **核心重點**　質詢要求分園區呈現水、電與碳排資料。答復列出民國 111 至 113 年用水及用電附表，碳排資料的年度範圍不同。
- **對應與用途**　第 2.1 節，核對三園區需求統計的年度與分母。
- **APA 第 7 版草稿**　國家科學及技術委員會（2025 年 7 月 1 日）。*檢送本會對貴委員口頭質詢之答復1份，請查照*（科會產字第1140045794號函）。[待補查]

#### L18｜臺灣 2024 年氣候

- **編號與檔案**　`L18`・`氣候年報_交通部氣象署.pdf`（40 頁）
- **篇名**　113 年氣候年報
- **作者**　[待補查]　**年份**　[待補查]　**來源**　113 年氣候年報，發行機關 [待補查]　**DOI**　[待補查]
- **核心重點**　全年平均總雨量接近氣候值，但降雨集中於梅雨季及颱風季。平均降雨日數比氣候值少 14.8 日。
- **對應與用途**　第 2.1 節，說明年度總量可能掩蓋季節性缺水。
- **APA 第 7 版草稿**　*113 年氣候年報*（[待補查]）。[待補查]。[待補查]

#### L19｜新竹科學園區

- **編號與檔案**　`L19`・`氣候變遷下的水資源供應與產業發展—以新竹科學園區為例.pdf`（176 頁）
- **篇名**　氣候變遷下的水資源供應與產業發展－以新竹科學園區為例
- **作者**　鐘藝方　**年份**　2024　**來源**　碩士論文，國立臺灣師範大學地理學系　**DOI**　[待補查]
- **核心重點**　論文以竹科探討氣候變遷下的供水與產業發展。附表列出 RCP8.5 情境下各模式在 2081–2100 年的月平均流量變化率。
- **對應與用途**　第 2.1 節，將竹科個案延伸至中科及南科，區隔長期情境與短期預警。
- **APA 第 7 版草稿**　鐘藝方（2024）。*氣候變遷下的水資源供應與產業發展－以新竹科學園區為例*〔碩士論文，國立臺灣師範大學地理學系〕。[待補查]

### 2.2 公部門旱災風險治理與風險矩陣

#### L05｜竹科、寶山與寶二水庫

- **編號與檔案**　`L05`・`water-16-01746.pdf`（19 頁）
- **篇名**　Impact Assessment of Climate Change on Water Supply to Hsinchu Science Park in Taiwan
- **作者**　Lee, T.-Y., Lai, Y.-P., Teng, T.-Y., & Chiu, C.-C.　**年份**　2024　**來源**　*Water, 16*([待補查]), 1746　**DOI**　10.3390/w16121746
- **核心重點**　研究將流域來水與兩座水庫的操作連結。不同氣候情境下分別模擬入流、出流及蓄水量。
- **對應與用途**　第 2.2 節，以雙庫供水關係檢視單庫指標的限制。
- **APA 第 7 版草稿**　Lee, T.-Y., Lai, Y.-P., Teng, T.-Y., & Chiu, C.-C. (2024). Impact assessment of climate change on water supply to Hsinchu Science Park in Taiwan. *Water, 16*([待補查]), 1746. https://doi.org/10.3390/w16121746

#### L12｜臺灣旱災應變

- **編號與檔案**　`L12`・`08旱災災害防救業務計畫_1130905核定版_.pdf`（124 頁）
- **篇名**　旱災災害防救業務計畫
- **作者**　經濟部　**年份**　2024　**來源**　經濟部，民國 113 年 10 月核定版　**DOI**　[待補查]
- **核心重點**　計畫回顧臺灣西部少雨及中部水庫蓄水下降的情形。因應措施包括跨域分工、調水及尋找替代水源。
- **對應與用途**　第 2.2 節，建立警示等級與行政處置的對照表。
- **APA 第 7 版草稿**　經濟部（2024 年 10 月）。*旱災災害防救業務計畫*。[待補查]

#### L20｜臺灣水源與農業灌溉

- **編號與檔案**　`L20`・`第七篇-作物制度與水源計畫.pdf`（79 頁）
- **篇名**　[待補查]
- **作者**　[待補查]　**年份**　[待補查]　**來源**　機關及出版資料 [待補查]　**DOI**　[待補查]
- **核心重點**　首章從降雨時空不均與河川洪枯差距解釋可利用水量的限制。文中也討論產業發展帶來的用水需求增加。
- **對應與用途**　第 2.2 節，引出農工用水調配問題，引用數值前須查統計年代。
- **APA 第 7 版草稿**　*[待補查]*（[待補查]）。[待補查]。[待補查]

### 2.3 GIS 空間決策與設施脆弱度

#### L02｜工業設施選址

- **編號與檔案**　`L02`・`Industrial Site Selection Methodologies, Advances and Challenges.pdf`（30 頁）
- **篇名**　Industrial Site Selection: Methodologies, Advances and Challenges
- **作者**　Wang, D., Zhu, Y., Mao, X., Wang, J., & Ji, X.　**年份**　2025　**來源**　*Appl. Sci., 15*([待補查]), 11379　**DOI**　10.3390/app152111379
- **核心重點**　研究整理工業選址的適宜性準則與資料來源。作者也討論不同條件下的方法限制及資料缺口。
- **對應與用途**　第 2.3 節，說明既有園區監測與新址評選的決策差異。
- **APA 第 7 版草稿**　Wang, D., Zhu, Y., Mao, X., Wang, J., & Ji, X. (2025). Industrial site selection: Methodologies, advances and challenges. *Appl. Sci., 15*([待補查]), 11379. https://doi.org/10.3390/app152111379

#### L06｜印度首都區周邊城工交界水域

- **編號與檔案**　`L06`・`Shukla …等 - 2025 - Integrative Assessment of Surface Water Contamination Using GIS, WQI, and Machine Learning in Urban–.pdf`（26 頁）
- **篇名**　Integrative Assessment of Surface Water Contamination Using GIS, WQI, and Machine Learning in Urban–Industrial Confluence Zones Surrounding the National Capital Territory of the Republic of India
- **作者**　Shukla, B. K., Gupta, L., Parashar, B., Sharma, P. K., Sihag, P., & Shukla, A. K.　**年份**　2025　**來源**　*Water, 17*([待補查]), 1076　**DOI**　10.3390/w17071076
- **核心重點**　研究整合地理資訊與水質指數，評估地表水污染。分析涵蓋有機與無機污染物的分布及影響。
- **對應與用途**　第 2.3 節，借用指標製圖方式，另定水量風險尺度。
- **APA 第 7 版草稿**　Shukla, B. K., Gupta, L., Parashar, B., Sharma, P. K., Sihag, P., & Shukla, A. K. (2025). Integrative assessment of surface water contamination using GIS, WQI, and machine learning in urban–industrial confluence zones surrounding the National Capital Territory of the Republic of India. *Water, 17*([待補查]), 1076. https://doi.org/10.3390/w17071076

#### L11｜電網與高脆弱度電塔

- **編號與檔案**　`L11`・`以空間資訊技術建立電網脆弱度自然因素風險評估模型之研究.pdf`（82 頁）
- **篇名**　以空間資訊技術建立電網脆弱度自然因素風險評估模型之研究
- **作者**　許又婕　**年份**　2024　**來源**　碩士論文，國立政治大學地政學系　**DOI**　[待補查]
- **核心重點**　研究將山崩、地震、淹水、雷擊及電網結構納入脆弱度地圖。作者再針對高脆弱度電塔套疊災害資料進行個案分析。
- **對應與用途**　第 2.3 節，由區域地圖追溯到個別供水設施。
- **APA 第 7 版草稿**　許又婕（2024）。*以空間資訊技術建立電網脆弱度自然因素風險評估模型之研究*〔碩士論文，國立政治大學地政學系〕。[待補查]

### 2.4 水文深度學習預測與 LLM 文本預警整合

#### L07｜區域水資源與回收利用

- **編號與檔案**　`L07`・`Accounting for regional water recyclability or scarcity using Machine Learning and Pinch Analysis.pdf`（18 頁）
- **篇名**　Accounting for regional water recyclability or scarcity using Machine Learning and Pinch Analysis
- **作者**　Chin, H. H., Varbanov, P. S., [待補查]（Jiˇrí Jaromír Klemeˇs）, & Tan, R. R.　**年份**　2022　**來源**　*Journal of Cleaner Production, 368*([待補查]), 133260　**DOI**　10.1016/j.jclepro.2022.133260
- **核心重點**　研究把機器學習與製程整合工具結合。分析以水質瓶頸、缺水及回收潛力為重點。
- **對應與用途**　第 2.4 節，分辨回收潛力評估與缺水事件預測。
- **APA 第 7 版草稿**　Chin, H. H., Varbanov, P. S., [待補查]（Jiˇrí Jaromír Klemeˇs）, & Tan, R. R. (2022). Accounting for regional water recyclability or scarcity using machine learning and pinch analysis. *Journal of Cleaner Production, 368*([待補查]), 133260. https://doi.org/10.1016/j.jclepro.2022.133260

#### L08｜水文時空資料與流量

- **編號與檔案**　`L08`・`Research on Hydrological Forecasting at Spatiotemporal.pdf`（5 頁）
- **篇名**　Research on Hydrological Forecasting at Spatiotemporal Distribution Prediction of Water Resources Based on CNN and LSTM
- **作者**　Xiang, X.　**年份**　2025　**來源**　In *2025 2nd International Conference on Intelligent Computing and Data Analysis (ICDA 2025)* (pp. [待補查]). ACM　**DOI**　10.1145/3772726.3772775
- **核心重點**　卷積網路擷取水文資料的空間型態。長短期記憶網路利用降水、氣溫及土壤水分等資訊學習時間依賴。
- **對應與用途**　第 2.4 節，比較加入空間資訊前後的預測表現。
- **APA 第 7 版草稿**　Xiang, X. (2025). Research on hydrological forecasting at spatiotemporal distribution prediction of water resources based on CNN and LSTM. In *2025 2nd International Conference on Intelligent Computing and Data Analysis (ICDA 2025)* (pp. [待補查]). ACM. https://doi.org/10.1145/3772726.3772775

#### L09｜多站水質監測

- **編號與檔案**　`L09`・`W-WaveNet A multi-site water quality prediction model incorporating adaptive graph convolution and CNN-LSTM.pdf`（24 頁）
- **篇名**　W-WaveNet: A multi-site water quality prediction model incorporating adaptive graph convolution and CNN-LSTM
- **作者**　Yang, S., Zhong, S., & Chen, K.　**年份**　2024　**來源**　*PLoS ONE, 19*(3), e0276155　**DOI**　10.1371/journal.pone.0276155
- **核心重點**　模型利用測站間的關聯預測水質。結論指出，在平均相關站點較多的資料集上，預測改善較明顯。
- **對應與用途**　第 2.4 節，檢驗三區序列關聯後再決定是否共用模型。
- **APA 第 7 版草稿**　Yang, S., Zhong, S., & Chen, K. (2024). W-WaveNet: A multi-site water quality prediction model incorporating adaptive graph convolution and CNN-LSTM. *PLoS ONE, 19*(3), e0276155. https://doi.org/10.1371/journal.pone.0276155

#### L10｜流域地下水位

- **編號與檔案**　`L10`・`Watershed groundwater level multistep ahead forecasts by fusing convolutional-based autoencode.pdf`（13 頁）
- **篇名**　Watershed groundwater level multistep ahead forecasts by fusing convolutional-based autoencoder and LSTM models
- **作者**　Kow, P.-Y., Liou, J.-Y., Sun, W., Chang, L.-C., & Chang, F.-J.　**年份**　2024　**來源**　*Journal of Environmental Management, 351*([待補查]), 119789　**DOI**　10.1016/j.jenvman.2023.119789
- **核心重點**　研究將卷積自編碼器與 LSTM 結合，預測未來三個月的地下水位。作者選用 HBV-light 與 LSTM 作為比較基準。
- **對應與用途**　第 2.4 節，按預測期分別比較基準，另驗證水庫適用性。
- **APA 第 7 版草稿**　Kow, P.-Y., Liou, J.-Y., Sun, W., Chang, L.-C., & Chang, F.-J. (2024). Watershed groundwater level multistep ahead forecasts by fusing convolutional-based autoencoder and LSTM models. *Journal of Environmental Management, 351*([待補查]), 119789. https://doi.org/10.1016/j.jenvman.2023.119789

#### L13｜智慧城市洪水預警

- **編號與檔案**　`L13`・`A Context-Aware Flood Warning Framework Integrating Ensemble Learning and LLMs.pdf`（25 頁）
- **篇名**　A Context-Aware Flood Warning Framework Integrating Ensemble Learning and LLMs
- **作者**　Abi Sen, A. A., Aljohani, F. H., Bahbouh, N. M., Mnaouer, A. B., Tayan, O., & Alkhodre, A. B.　**年份**　2026　**來源**　*GeoHazards, 7*([待補查]), 35　**DOI**　10.3390/geohazards7010035
- **核心重點**　框架先以多種模型分析感測資料，再用大型語言模型與深度學習分析社群文本。系統依受影響地區、時間等情境產生警示。
- **對應與用途**　第 2.4 節，改用旱災通報，盲測雙模型衝擊分級及其與機率的結合。
- **APA 第 7 版草稿**　Abi Sen, A. A., Aljohani, F. H., Bahbouh, N. M., Mnaouer, A. B., Tayan, O., & Alkhodre, A. B. (2026). A context-aware flood warning framework integrating ensemble learning and LLMs. *GeoHazards, 7*([待補查]), 35. https://doi.org/10.3390/geohazards7010035

#### L14｜水文與洪水預測研究

- **編號與檔案**　`L14`・`Deep_Learning_Approaches_for_Hydrological_Forecast.pdf`（54 頁）
- **篇名**　Deep Learning Approaches for Hydrological Forecasting: A Systematic Review
- **作者**　Singh, L. S., Singh, K. N., Singh, K. R., Hoque, N., & Bhattacharyya, D. K.　**年份**　2025　**來源**　*Rev. int. métodos numér. cálc. diseño ing., 41*(4), 62　**DOI**　10.23967/j.rimni.2025.10.67112
- **核心重點**　回顧涵蓋 2018 至 2025 年發表的水文預測研究。作者整理深度學習模型及其表現，涉及 LSTM、GRU 與卷積網路等架構。
- **對應與用途**　第 2.4 節，界定候選模型，另查水庫情境的直接證據。
- **APA 第 7 版草稿**　Singh, L. S., Singh, K. N., Singh, K. R., Hoque, N., & Bhattacharyya, D. K. (2025). Deep learning approaches for hydrological forecasting: A systematic review. *Rev. int. métodos numér. cálc. diseño ing., 41*(4), 62. https://doi.org/10.23967/j.rimni.2025.10.67112

> 書目核對提示：L01、L02 的 DOI 依首頁斷行接合，L07、L10 取自詮釋資料的 subject。L07 第三作者的變音符號錯位，暫留抽取字形。L16 頁眉的「第五十一期」不足以確定卷期拆分。L18 的 113 年是觀測年度。L20 僅見「第一章 概述」，檔名不作正式題名。

## 三、第二章核心「文獻比較矩陣表」（論文表 2-1 草案）

「是」須明載完整功能，「部分」須確認同一流程已有部分構件，「否」須有明確排除證據。其餘列「無法從摘要確認」。髒值閘門指對開放資料異常值實施檢核與攔截。單做 GIS 套疊無法確認具備跨園區網路決策功能。末欄列本研究待處理的問題，不能據此斷言原作未做。末列依定案設計填寫，尚待實證。

| 編號／作者(年) | 研究場域與對象 | 核心方法 | 處理開放資料髒值閘門 | 機率預測×文本衝擊 | 跨園區 WebGIS 決策系統 | 研究缺口與本研究對應 |
|---|---|---|---|---|---|---|
| L01／Lepawsky（2024） | 全球半導體廠址 | 廠址與水壓力圖層套疊 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 區分長期暴露與短期供水警報 |
| L02／Wang 等（2025） | 工業設施選址 | 選址方法回顧 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 說明既有園區監測與新址評選的決策差異 |
| L03／Wu 等（2025） | 運算服務與資料中心 | SCARF 水壓力加權 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 解釋相同用水量在不同供水區的意義 |
| L04／[待補查]（2025） | 89 個流域、140 座生產設施 | Waterplan 多指標評估 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 由全球熱點轉向三園區在地供水條件 |
| L05／Lee 等（2024） | 竹科、寶山與寶二水庫 | SWAT 與水庫操作模式耦合 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 以雙庫供水關係檢視單庫指標的限制 |
| L06／Shukla 等（2025） | 印度首都區周邊城工交界水域 | GIS、水質指數與機器學習 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 借用指標製圖方式，另定水量風險尺度 |
| L07／Chin 等（2022） | 區域水資源與回收利用 | 機器學習與夾點分析 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 分辨回收潛力評估與缺水事件預測 |
| L08／Xiang（2025） | 水文時空資料與流量 | CNN–LSTM | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 比較加入空間資訊前後的預測表現 |
| L09／Yang 等（2024） | 多站水質監測 | W-WaveNet 自適應圖卷積與 CNN–LSTM | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 檢驗三區序列關聯後再決定是否共用模型 |
| L10／Kow 等（2024） | 流域地下水位 | ConvAE–LSTM 多步預測 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 按預測期分別比較基準，另驗證水庫適用性 |
| L11／許又婕（2024） | 電網與高脆弱度電塔 | 自然災害套疊與線密度分析 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 由區域地圖追溯到個別供水設施 |
| L12／經濟部（2024） | 臺灣旱災應變 | 業務計畫與抗旱經驗回顧 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 建立警示等級與行政處置的對照表 |
| L13／Abi Sen 等（2026） | 智慧城市洪水預警 | 集成學習、物聯網與 LLM | 無法從摘要確認 | 部分 | 無法從摘要確認 | 改用旱災通報，盲測雙模型衝擊分級及其與機率的結合 |
| L14／Singh 等（2025） | 水文與洪水預測研究 | 深度學習系統性回顧 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 界定候選模型，另查水庫情境的直接證據 |
| L15／IPCC（2023） | 全球氣候與永續發展 | 綜合評估 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 交代氣候治理背景，非平穩性另補專論 |
| L16／李明營等（2023） | 臺灣 2020–2021 年大旱 | 雨量統計與大尺度環流分析 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 設計跨季枯水回測，避免以單一氣候因子歸因 |
| L17／國家科學及技術委員會（2025） | 臺灣各科學園區 | 立法院質詢答復與分區附表 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 核對三園區需求統計的年度與分母 |
| L18／[待補查]（[待補查]） | 臺灣 2024 年氣候 | 年統計與分季比較 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 說明年度總量可能掩蓋季節性缺水 |
| L19／鐘藝方（2024） | 新竹科學園區 | 氣候情境下月平均流量變化比較 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 將竹科個案延伸至中科及南科，區隔長期情境與短期預警 |
| L20／[待補查]（[待補查]） | 臺灣水源與農業灌溉 | 水資源利用概況分析 | 無法從摘要確認 | 無法從摘要確認 | 無法從摘要確認 | 引出農工用水調配問題，引用數值前須查統計年代 |
| 本研究（2026–2027） | 竹科、中科、南科及其供水系統 | LSTM 機率預測、LLM 雙模型盲測、5×5 風險矩陣 | 是（規劃 6 道） | 是（規劃 L×I） | 是（規劃） | 逐區追溯資料異常、預警分數與行政處置 |

L05 說明水庫操作會影響如何界定竹科供水問題，L12 提供抗旱處置脈絡，L13 則示範感測資料與文本如何共同形成警示。三者之間仍有一個值得驗證的問題：在相同預警提前期下，加入通報衝擊分級後，能否比單用缺水機率更早辨認需要跨區調度的事件，同時控制誤報？

## 四、文獻數量健檢與建議精準補強清單

### 1. 獨立作品估算

舊稿 14 段扣除 2 個標題，得到 12 筆。加上 20 份 PDF，合計 32 筆。依題名、機關、文號或 DOI 可配對 7 筆（L12–L17、L19），另有 1 筆疑似重複（L18）。以作品為單位，暫估 **32－7－0～1，即 24–25 篇**，包含政府網頁、報告及公文。書目不全者仍須查核，不能全數視為同儕審查論文。

依本次指定的臺灣社會科學／行政管理碩論寫作參考值，總量約 40–60 篇，核心精讀 15–20 篇。這是規劃參考，未據以認定政大行管所設有篇數門檻。若以 40–55 篇為目標，到 40 篇尚缺 **15–16 篇**，到 55 篇尚缺 **30–31 篇**。建議先從每個方向篩選 1–2 篇，去重後優先補足直接支撐方法與行政判讀的研究。

### 2. 四類定錨文獻與 12 個檢索方向

**待透過 OpenAlex/CrossRef 查核實本後再正式引用，本表不預填未查核書目。** 中文公文與業務計畫另回發文機關核對版本。

| 類別 | 檢索方向與關鍵詞 | 欲回答的問題 |
|---|---|---|
| 水文非平穩性 | 01 水資源規劃經典 `hydrologic nonstationarity stationarity water management` | 歷史分布何時不宜直接外推？ |
| 水文非平穩性 | 02 氣候轉變與模型移轉 `differential split sample test drought` | 用濕年訓練後，枯年誤差如何變化？ |
| 水文非平穩性 | 03 滾動驗證 `rolling origin hydrology concept drift` | 固定與更新訓練窗何者穩定？ |
| 預測基礎 | 04 LSTM 原始方法 `long short-term memory gradient long dependencies` | 記憶機制如何處理長期依賴？ |
| 預測基礎 | 05 水庫多期基準 `reservoir storage forecast persistence seasonal naive LSTM` | 預測能否超越延續值與季節基準？ |
| 預測基礎 | 06 機率校準 `reservoir drought probability reliability Brier score` | 低蓄水事件機率如何驗證與分級？ |
| 風險與治理 | 07 矩陣效度 `5×5 risk matrix likelihood impact ordinal ranking` | 同分異質及排序誤差如何處理？ |
| 風險與治理 | 08 早期預警系統 `people-centred EWS warning dissemination response` | 誰接收警報，何時啟動行動？ |
| 風險與治理 | 09 災害協作 `collaborative governance drought interagency coordination` | 機關如何分工及處理判讀分歧？ |
| 臺灣公部門 | 10 政府開放資料、品質治理、缺值、異常值 | 如何記錄攔截與更正責任？ |
| 臺灣公部門 | 11 跨機關資料整合、水情、空間資料互通 | 如何對齊測站、供水區及更新時間？ |
| 臺灣公部門 | 12 旱災應變、水情燈號、停灌補償、科學園區限水 | 哪些決策需要提前通知及協調？ |

回應「氣候劇變還需要歷史訓練嗎？」時，可先說明歷史資料提供可回測的季節與蓄水變化紀錄，再把跨年代適用性列為待驗證假設。建議依時間切分訓練及測試資料，保留極端枯水期，分別報告一般期與枯水期的校準誤差，據以判斷是否需要更新模型。

### 附：下一週第二章無痛寫作順序

| 時間 | 節次 | 目標字數 | 先完成的段落 |
|---|---|---:|---|
| 第 1–2 天 | 2.1 | 2,000 | 由 L16、L18 的季節差異切入，再用 L01、L17、L19 連結產業暴露與園區需求 |
| 第 3 天 | 2.2 | 1,800 | 對照 L05、L12，從供水限制寫到行政處置，標出矩陣理論待補處 |
| 第 4 天 | 2.3 | 1,200 | 比較 L02、L06、L11 的分析單位，說明跨園區地圖要支援的判斷 |
| 第 5–6 天 | 2.4 | 2,000 | 先寫 L14、L10 的模型基準，再以 L13 引出雙模型盲測與整合驗證 |
| 合計 | 四節 | **7,000** | 第 7 天核對表 2-1、逐段引文及待補查欄位 |
