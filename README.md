# Wootz Core · v0.1.0-rc.1

*Experimental systems language and offline toolkit. Compile typed Wootz modules to C11 and build native command-line programs with a local C compiler.*

Wootz Core prüft typisierte Module, erzeugt C11 und baut mit dem lokalen C-Compiler native Programme. Der erste Release-Kandidat enthält die Sprache, den Compiler, eine kleine Standardbibliothek und fünf Werkzeuge. Eine Installation braucht weder Konto noch Netzwerkverbindung. Sprache, ABI und Diagnoseformate können sich ändern.

## Ein Projekt in zwei Modulen

Aus einem vertrauenswürdigen, entpackten Quellpaket unter Linux oder macOS starten. Benötigt werden Python 3.11 oder neuer als `python3`, ein C11-Compiler als `cc`, der Linker und die lokalen Entwicklungsheader. Ein normales Benutzerkonto genügt. Die Werkzeuge führen Programme mit den Rechten dieses Kontos aus.

```sh
python3 -B tools/core/smoke.py
work=$(mktemp -d)
python3 -B -m tools.install --prefix "$work/kit"
bin="$work/kit/bin"
"$bin/wootz" --version
"$bin/wootz" init counter --directory "$work/counter"
"$bin/wootz" check --project "$work/counter"
"$bin/wootz" test --project "$work/counter"
"$bin/wootz" build --project "$work/counter" -o "$work/count"
printf 'hello\n' | "$work/count"
```

Die letzte Zeile ergibt `bytes=6`. Der Zeilenumbruch ist ein Byte. Im erzeugten Projekt enthält `main.wz` die Funktionen für Start, Eingabeblöcke und Abschluss. `bytes.wz` stellt die Hilfsfunktion bereit. `wootz.json` nennt die Quellen und den Einstieg. Der Projekttest vergleicht die Ausgabe für `input.txt` bytegenau mit `expected.txt`. Der Installer und der Build lehnen bereits vorhandene Ziele ab.

## Beispiele zum Ausprobieren

Die folgende Funktion zählt ASCII-Ziffern in einer Byteansicht. Die rechte Grenze der Schleife ist exklusiv. Der Akkumulator vom Typ `u64` rechnet bei Überlauf modulo 2⁶⁴.

```wz check
module example;
export fn digits(data: []u8) -> u64 {
    var count: u64 = 0;
    for i in 0..len(data) {
        if data[i] >= 48 && data[i] <= 57 {
            count = count + 1;
        }
    }
    return count;
}
```

Das nächste Beispiel muss der Compiler mit `E_TYPE` zurückweisen.

```wz fail E_TYPE
module invalid;
export fn count() -> u64 { return true; }
```

Ein natives Programm zählt Ausrufezeichen über alle Eingabeblöcke hinweg.

```wz run marks punctuation
module punctuation;
struct State { count: u64 }
struct Report { marks: u64 }

export fn marks_start() -> State {
    return State(0);
}

export fn marks_feed(previous: State, chunk: []u8) -> State throws {
    var count: u64 = previous.count;
    for i in 0..len(chunk) {
        if chunk[i] == 33 { count = count + 1; }
    }
    return State(count);
}

export fn marks_finish(previous: State) -> Report throws {
    return Report(previous.count);
}
```

```wdoc-input
Hello!
Go!!
```

```wdoc-output
marks=3
```

## Das eigene Ergebnis prüfen

In derselben Shell die drei Beispiele oben prüfen, den letzten Codeblock kompilieren und ausführen sowie weitere Werkzeuge erproben.

```sh
"$bin/wdoc" --run --json README.md
"$bin/wfind" --ext .wz module "$work/counter"
printf 'I ready\nERROR failed\n' | "$bin/wlog" --agent --summary
printf '@@ -1 +1 @@\n-old\n+new\n' | "$bin/wdiff" --json
printf '9\n6\n3\n' | "$bin/wbench" --samples - --json
"$bin/wootz" --diagnostics json check --project "$work/counter"
"$bin/wootz" guide --json
```

`wdoc` prüft markierte Beispiele, `wfind` sucht wörtlich, `wlog` klassifiziert Meldungen, `wdiff` zählt Änderungen und `wbench` wertet Zeitstichproben aus. `wootz guide` beschreibt eine Auswahl von Schleifenkonstruktionen. Die Werkzeuge bieten keine Isolation. Nur geprüfte Programme, Dokumente, Quellen und Befehle verwenden. Vor dem Teilen von Ausgaben lokale Pfade und vertrauliche Daten entfernen.

## Optionaler Architekturvergleich

```sh
python3 -B -m tools.portable --output "$work/native.json"
python3 -B -m tools.portable --audit "$work/native.json"
```

Dieser zusätzliche Linux-Test benötigt GCC, G++, Rust mit Edition 2021 und einen passenden Assembler. Er prüft Ziffernzählung mit 23 Eingaben gegen Wootz, C11, C++20, Rust und handgeschriebene Assembly. Ziele sind x86-64, ARMv7, AArch64 und RISC-V 64. Für `--qemu arm64` werden zusätzlich eine statische Cross-Toolchain, das Rust-Ziel und QEMU benötigt. Aus der Emulation werden keine Laufzeiten des Zielprogramms abgeleitet.

Für eine experimentelle C11-Ausgabe mit bedingter AVX2-Variante ist `python3 -B -m compiler.simd14c compiler/examples/planes14b.wz` verfügbar. Der Zielcompiler entscheidet anhand seiner Optionen, ob er die Variante aktiviert. Die CPU wird zur Laufzeit nicht automatisch erkannt.

## Prüfsummen, Beiträge und Lizenz

Vor dem Einsatz Quelle und Herkunft prüfen. Mit `sha256sum -c SHA256SUMS` unter Linux oder `shasum -a 256 -c SHA256SUMS` unter macOS die Dateien vergleichen. Die Liste erkennt versehentliche Änderungen. Für die Herkunft eine unabhängige Referenz verwenden. Im Paketstamm stehen `CONTRIBUTING.md` mit der Anleitung für Beiträge, `VERSION` und der vollständige Lizenztext in [LICENSE](LICENSE). Lizenzkennung für Wootz Core ist `Apache-2.0 WITH LLVM-exception`.
