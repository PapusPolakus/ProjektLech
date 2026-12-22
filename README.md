# ProjektLech - FireNet

**FireNet** to symulacja bezprzewodowej sieci sensorycznej (WSN) do wczesnego wykrywania pożarów lasu.
Każdy element sieci działa jako **osobny proces we własnej konsoli**.

![Symulacja w konsolach](docs/img/konsole_pozar.png)

**Dokumentacja projektu:**
- sprawozdanie: [`docs/sprawozdanie.docx`](docs/sprawozdanie.docx) i [`docs/sprawozdanie.pdf`](docs/sprawozdanie.pdf),
- prezentacja: [`docs/prezentacja.pptx`](docs/prezentacja.pptx) i [`docs/prezentacja.pdf`](docs/prezentacja.pdf),
- surowe wyniki eksperymentów: [`wyniki/wyniki.json`](wyniki/wyniki.json).

## Procesy

![Architektura](docs/img/architektura.png)

| Proces | Skrypt | Co robi |
|---|---|---|
| Środowisko (las) | `srodowisko.py` | Symuluje las i rozprzestrzenianie się pożaru, odpowiada na odczyty czujników, niszczy węzły objęte ogniem. Pokazuje mapę lasu w konsoli i przyjmuje komendy. |
| Brama (stacja bazowa) | `brama.py` | Rozsyła beacony routingu, odbiera raporty, potwierdza je (ACK), podnosi alarm pożarowy, szacuje położenie ogniska, liczy statystyki. |
| Węzeł 1..N | `wezel.py --id N` | Mierzy temperaturę, CO i wilgotność, wykrywa pożar, przełącza tryby pracy, przekazuje raporty innych węzłów do bramy (routing wieloskokowy z ARQ). |

Procesy komunikują się przez UDP na `127.0.0.1` (porty od 47000). Do uruchomienia wystarczy Python 3.10+,
bez dodatkowych bibliotek.

## Uruchomienie

```bash
python uruchom.py
```

Skrypt losuje topologię, zapisuje scenariusz do `run/scenario.json` i otwiera 10 okien konsoli
(środowisko, brama, 8 węzłów). Okno, w którym go uruchomiono, służy do sterowania:
`ogien [x y]` podpala las, `koniec` zamyka całą symulację i wypisuje podsumowanie.

Okna otwierane są w systemowym terminalu: na Windows w nowych oknach `cmd`, na macOS w aplikacji Terminal,
na Linuksie w `gnome-terminal`, `konsole`, `xfce4-terminal`, `mate-terminal` albo `xterm`.
Gdy żaden nie jest dostępny, symulacja uruchamia się w sesji `tmux`.

Przydatne opcje:

```bash
python uruchom.py --wezly 9 --seed 7         # inna liczba węzłów / inna topologia
python uruchom.py --zaplon 200 --punkt 150 230 --wiatr 90   # zapłon w 200 s, w punkcie (150, 230), wiatr na północ
python uruchom.py --zaplon -1                # bez automatycznego zapłonu - podpalasz ręcznie
python uruchom.py --skala 20                 # szybszy upływ czasu (domyślnie x10)
python uruchom.py --bateria 0.5              # mała bateria - widać wyczerpywanie się węzłów
python uruchom.py --tryb tmux                # wszystko w sesji tmux (tmux attach -t firenet)
python uruchom.py --tryb bez-okien --czas 60 # bez okien, logi do run/logs, koniec po 60 s
```

Procesy można też uruchamiać ręcznie w osobnych terminalach, po wcześniejszym wygenerowaniu
`run/scenario.json` przez `uruchom.py`: `python srodowisko.py`, `python brama.py`, `python wezel.py --id 3`.

Komendy w oknie środowiska: `ogien` (losowy punkt), `ogien 120 250`, `wiatr 90 1.5` (kierunek w stopniach, siła), `koniec`.

## Model

**Las i pożar.** Obszar 400 m x 300 m podzielony na komórki 10 m x 10 m. Pożar rozprzestrzenia się
jak automat komórkowy: płonąca komórka zapala sąsiednią z prawdopodobieństwem rosnącym z wiatrem
(`p = p0 * exp(siła * cos(kąt do wiatru)) / odległość`), pali się przez 30 kroków po 10 s i gaśnie.
Temperatura w punkcie to cykl dobowy, szum czujnika i ciepło od płonących komórek, zanikające wykładniczo
z odległością. Stężenie CO zależy od odległości i jest większe z wiatrem (smuga dymu). Wilgotność spada
wraz z temperaturą. Czujniki czasem dają chwilowe błędne odczyty, z których mogą powstawać fałszywe alarmy.

**Węzeł.**
- *Detekcja:* każdy węzeł utrzymuje własną linię bazową temperatury (EWMA). Przekroczenie to
  T > baza + 12 °C albo CO > 15 ppm. Alarm wymaga **2 kolejnych** przekroczeń, co odfiltrowuje błędne odczyty.
- *Tryb adaptacyjny:* normalnie pomiar co 60 s. Po miękkiej anomalii (T > baza + 4 °C lub CO > 3 ppm)
  węzeł przechodzi w tryb **CZUWANIA** (pomiar co 10 s) i rozsyła `WAKE`, który budzi sąsiadów.
- *Energia:* model radia pierwszego rzędu (`E_tx = k(E_elec + eps * d²)`, `E_rx = k * E_elec`)
  plus koszt pomiaru i pobór w uśpieniu. Bateria jest przeskalowana do 10 J.

**Sieć.**
- *Radio:* zasięg 130 m. Do 70% zasięgu pakiet dochodzi zawsze, dalej skuteczność spada liniowo do 60%
  na granicy zasięgu. Utratę losuje nadawca, a sąsiedztwo wynika z pozycji zapisanych w scenariuszu.
- *Routing (drzewo gradientowe):* brama co 60 s rozsyła `BEACON` z liczbą skoków 0, a każdy węzeł
  wybiera rodzica z najmniejszą liczbą skoków i rozgłasza beacon dalej.
- *Niezawodność:* raporty idą unicastem do rodzica z potwierdzeniem `ACK` i do 3 retransmisji.
  Gdy rodzic nie odpowiada (np. spłonął), węzeł wybiera inną trasę. Pętle wyklucza ścieżka zapisana w pakiecie.
- *Brama:* pierwszy raport z flagą alarmu podnosi **ALARM POŻAROWY**. Brama szacuje położenie ogniska
  ze średniej ważonej pozycji węzłów w alarmie i wykrywa węzły, które przestały raportować.

Środowisko wysyła bramie poza siecią informację o chwili zapłonu, wyłącznie po to, żeby zmierzyć czas wykrycia.

## Eksperymenty i wyniki

```bash
python eksperymenty.py                       # wszystkie serie (54 przebiegi, ok. 15 min)
python eksperymenty.py --eksperymenty tryby  # tylko porównanie strategii pomiarów
```

Skrypt uruchamia pełną sieć procesów w tle, równolegle kilka przebiegów. Każdy przebieg ma osobne porty
i katalog w `wyniki/przebiegi/`. Zbiorcze wyniki trafiają do `wyniki/wyniki.json`.
Zapłon następuje w 120 s, a przebieg trwa 25 min symulacji.

| Strategia pomiarów | Mediana wykrycia | Średnia wykrycia | PDR | Średnia moc węzła |
|---|---|---|---|---|
| adaptacyjna (60 s / 10 s) | 49 s | 78 s | 98,7% | 0,179 mW |
| stała co 60 s | 52 s | 97 s | 99,1% | 0,174 mW |
| stała co 10 s | 28 s | 68 s | 98,0% | 0,279 mW |

- Tryb adaptacyjny wykrywa pożar średnio o 18 s szybciej niż pomiar stały co 60 s
  (porównanie parami na tych samych scenariuszach), a zużywa tylko 3% więcej energii.
  Stały pomiar co 10 s jest szybszy, ale zużywa o 55% więcej energii.
- Potwierdzanie alarmu dwoma kolejnymi pomiarami zmniejsza liczbę fałszywych alarmów z 1,5 na godzinę do 0.
- Przy 12 węzłach rozrzut czasu wykrycia jest najmniejszy (maksymalnie 76 s), a PDR wynosi 99,9%.

Szczegóły, wykresy i omówienie są w sprawozdaniu.

## Pliki wynikowe pojedynczego uruchomienia

Po zakończeniu w `run/` znajdują się:
- `brama_podsumowanie.json` z czasem wykrycia, PDR (odsetkiem dostarczonych raportów), średnim opóźnieniem,
  węzłami w alarmie i szacowanym ogniskiem,
- `logs/*.log` z pełnymi logami każdego procesu.

## Testy

```bash
python -m pip install pytest
python -m pytest -q
```

Test integracyjny uruchamia wszystkie procesy w trybie bez okien i sprawdza, czy brama wykryje pożar.
