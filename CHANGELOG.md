# 0.1.4

- Optionale Ausschlüsse einzelner BLE-Empfänger, standardmäßig leer; dynamische Auswahl aus HA-Scannernamen und Quellen-IDs einschließlich bereits konfigurierter Offlinequellen.
- Einheitlicher Filter für Livepakete, Rohdaten-Snapshots und Initialisierungsnachweise. Änderungen erhalten erlaubte Beobachtungen; wieder zugelassene Quellen dürfen keinen älteren Cache als Heimkehr verwenden.
- Erweiterte Diagnose protokolliert ausgeschlossene frische Empfänge weiterhin ausdrücklich als ignoriert. Andere Bluetooth-Funktionen, Geräteidentitäten und Torsteuerung bleiben unverändert.

# 0.1.3

- Optionale erweiterte Protokollierung, standardmäßig aus: alle von HA empfangenen und validierten Raw-Empfänge mit Quelle, Name, Zeit, RSSI und Empfangspfad sowie je Quelle abgeleitete Abwesenheits-Timeouts und globale Anwesenheitswechsel.
- Asynchrone lokale JSONL-Aufzeichnung, rotierend maximal 15 MiB; begrenzte Queue/RAM-Verlauf und sichtbare Verlust-/Fehlerzähler. Neue Aktion `get_log` liest die letzten RAM-Ereignisse.
- Erster von HA akzeptierter BLE-Empfänger je gemeldeter Rückkehr als kleine Ankunftsübersicht und Tracker-Attribute; keine HA-Recorder-Schreibvorgänge pro Paket.
- Reines Umschalten der Diagnose ohne Neuladen oder Zurücksetzen der Anwesenheitserkennung. Anwesenheitsregeln und Entitätsidentitäten bleiben unverändert.

# 0.1.2

- Öffentliche Quellfassung ohne private Bluetooth-Adressen oder Beacon-Kennungen.
- Private Parameter werden ausschließlich über die Home-Assistant-Konfiguration gespeichert.
- Bestehende Geräte- und Entitätsidentitäten bleiben bei unveränderter Bluetooth-Adresse erhalten.
- Vor Übernahme einer älteren Installation die privaten Parameter in demselben Eintrag ergänzen.
