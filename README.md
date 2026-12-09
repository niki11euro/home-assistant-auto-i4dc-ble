# Auto i4dc BLE

Öffentliche Quellfassung einer eigenen Home-Assistant-Integration. Das Repository enthält ausschließlich Programmcode, neutrale Beschreibungen und synthetische Tests. Private Konfiguration, Logs und Fahrzeugdaten gehören nicht in dieses Repository.

## Installation und Updates

Im Home-Assistant-Marketplace dieses Repository als benutzerdefinierte Integration hinzufügen und installieren. Neue Versions-Tags zusammen mit der passenden `manifest.json`-Version veröffentlichen. Die normale Marketplace-Updateanzeige übernimmt die spätere Aktualisierung; ein eigener Updater ist nicht enthalten.

## Private Einrichtung

Unter **Einstellungen → Geräte & Dienste** die Integration hinzufügen und die lokal bekannten Werte eintragen: `address`, `auto_uuid`, `auto_major`, `auto_minor`, `kombi_uuid`, `kombi_major`, `kombi_minor`, `absence_timeout`. Die Einrichtung führt keine Hardwareabfrage aus.

## Bestehende Installationen

Die früheren privaten Fassungen enthielten feste Gerätekennungen im Quellcode. Diese Werte wurden absichtlich nicht veröffentlicht. Vor einer Übernahme müssen die bekannten privaten Werte in den bestehenden Konfigurationseintrag übernommen werden. **Nicht den alten Eintrag löschen.** Die Aktion **Neu konfigurieren** aktualisiert denselben Eintrag und prüft, dass die Bluetooth-Adresse unverändert bleibt. Dadurch bleiben die bisherigen Unique-IDs und Registry-Zuordnungen erhalten.

Vor dem ersten Update einer alten privaten Fassung muss ein Administrator die bisherigen Parameter in den bestehenden Eintrag oder eine streng auf Domain und Eintrags-ID begrenzte lokale Übergabedatei übernehmen. Die native `async_migrate_entry`-Funktion prüft die Adresse gegen die bestehende Unique-ID und aktualisiert ausschließlich denselben Eintrag über die Home-Assistant-API. Sie erfindet keine Kennungen, ändert keine Registry-IDs und startet keine Hardwareabfrage. Ohne vollständige passende Parameter wird die Migration mit einer klaren Meldung abgebrochen. Die private Übergabedatei bleibt bis zur gesonderten Bestätigung der dauerhaften Speicherung erhalten und wird danach vom Administrator entfernt. Spätere Updates benötigen diesen Übergang nicht. Vor der Migration eine gezielte Quellsicherung bereithalten. Diese Quellfassung wurde noch nicht auf einer realen Installation migriert.

## Betrieb

Die Integration beobachtet rohe Bluetooth-Werbepakete. Zwei vollständige iBeacon-Identitäten werden getrennt behandelt. Unbestätigte oder alte Pakete dürfen keine Anwesenheit vortäuschen. Die Integration betätigt keine Garage und verbindet sich nicht aktiv mit dem Sender.

## BLE-Empfänger gezielt ausschließen

In den **Optionen** können unter **Ausgeschlossene BLE-Empfänger** einzelne Quellen für diese Integration abgewählt werden. Die Auswahl zeigt die von HA bekannten Scannernamen mit Quellen-ID; bereits gespeicherte Ausschlüsse bleiben auch bei einem gerade nicht verfügbaren Scanner erhalten. Standardmäßig ist keine Quelle ausgeschlossen. Die privaten Quellen-IDs werden ausschließlich im lokalen Konfigurationseintrag gespeichert.

Ausgeschlossene Empfänger tragen weder über Live-Rohpakete noch über Scanner-Snapshots oder die Initialisierung aus Empfängeraktivität zur Anwesenheit bei. Die Bluetooth-Empfänger selbst, andere Integrationen und deren Einstellungen werden nicht verändert. Filteränderungen werden ohne Neuladen angewendet und erhalten die Beobachtungen weiterhin zugelassener Quellen. Entfällt die letzte verwertbare Paketquelle, beginnt der betroffene Tracker mit `unknown`; ein alter Cache erzeugt keine neue Heimkehr. Nach dem Wiederzulassen einer Quelle zählen erst Pakete, die nach dieser Änderung tatsächlich empfangen wurden.

Mit eingeschalteter erweiterter Protokollierung bleiben validierte neue Empfänge ausgeschlossener Quellen als `reception` mit `ignored: true`, `excluded: true` und `reason: excluded_scanner` sichtbar. Sie erzeugen keine Source-HOME-, Ankunfts- oder Anwesenheitsmeldung. So lässt sich ihre Reichweite weiter vergleichen, ohne sie zur Anwesenheitserkennung zu verwenden. Der Filter verändert keine Torsteuerung oder Geräte-/Entitätsidentitäten.

## Optionale erweiterte Protokollierung

Unter **Einstellungen → Geräte & Dienste → Auto i4dc BLE → Optionen** lässt sich **Erweiterte Protokollierung einschalten** aktivieren. Sie ist standardmäßig ausgeschaltet. Das Umschalten allein setzt die Anwesenheitserkennung nicht zurück und startet den Empfänger nicht neu.

Die Diagnose protokolliert **alle von HA empfangenen und validierten Rohdatenmeldungen** für beide Beacons mit Quellen-ID, zugehörigem Bluetooth-Scannernamen, falls verfügbar, originaler Empfangszeit in UTC, monotoner Paketzeit, RSSI und Empfangspfad (`callback`, `poll` oder `bootstrap_target`). Eine Deduplizierung oder Nichtübermittlung durch Funkempfänger und Transport kann sie nicht rückgängig machen; sie erfasst daher nicht zwingend jedes physikalisch ausgesendete Funkpaket.

Zusätzlich zeichnet sie je Quelle den ersten Empfang und eine nach der konfigurierten Abwesenheitsfrist abgeleitete Abwesenheit auf sowie globale Anwesenheitsänderungen. **`not_home` ist eine Timeout-Ableitung dieser Integration und keine Abwesenheitsmeldung des Senders oder Scanners.** Frische Rohdaten-Snapshots behalten ihre ursprüngliche Paketzeit; ein später Poll wird nicht als spätere Funkübertragung ausgegeben. Start-Caches, alte oder doppelte Pakete werden nicht als neue Empfänge protokolliert.

Bei einer tatsächlich gemeldeten Änderung von `not_home` nach `home` merkt sich die Integration außerdem den ersten von HA akzeptierten Empfänger. Höchstens 20 solcher Ankünfte stehen in `auto_i4dc_ble.get_status`; die letzten Werte stehen an der jeweiligen Tracker-Entität als `last_arrival_*`. Startzustände `unknown → home` zählen nicht als Ankunft. Gemeint ist der erste **von HA akzeptierte** Empfänger, nicht zwingend der physikalisch früheste Funkempfang. Weitere Pakete aktualisieren diese Attribute nicht; es entstehen keine HA-Recorder-Schreibvorgänge pro Paket.

Die Aktion `auto_i4dc_ble.get_log` liefert die letzten 1 bis 1000 Ereignisse aus dem Arbeitsspeicher (`limit`, standardmäßig 100). `get_status` zeigt Aufzeichnungsstatus, Queue-, Schreib- und Verlustzähler. Diese Informationen sind auch bei einer auf Warnungen begrenzten Log-Stufe abrufbar; die Integration verändert keine Logger-Einstellungen.

Ereignisse werden asynchron gebündelt unter `<HA-Konfigurationsordner>/auto_i4dc_ble_debug/` in drei rotierende JSONL-Dateien à maximal 5 MiB geschrieben. Verzeichnis und Dateien sind auf `0700` beziehungsweise `0600` begrenzt. Ältere Dateien werden überschrieben. Die Queue ist auf 2000 Ereignisse, der RAM-Verlauf auf 1000 Ereignisse begrenzt; Überlauf und Schreibfehler erscheinen im Status als Zähler. Die BLE-Verarbeitung führt keine Dateioperationen aus und wartet nicht auf die Festplatte.

Ausschalten beendet neue Aufzeichnungen; bestehende Logdateien und bereits vom HA-Recorder gespeicherte Ankunftsattribute bleiben erhalten. Neuladen oder ein HA-Neustart leert den RAM-Verlauf, nicht die lokalen Dateien. Die Ankunftsattribute werden beim Ausschalten entfernt. Die Protokollierung beeinflusst weder Anwesenheitsregeln noch Torsteuerung und verändert keine Geräte- oder Entitäts-IDs. Quellen-IDs, Scannernamen und Anwesenheitszeiten sind privat und gehören nicht in öffentliche Fehlerberichte oder GitHub. Heruntergeladene Integrationsdiagnosen enthalten keine Paketereignisse und anonymisieren Quellen-/Namensangaben der Ankunftsübersicht.

## Prüfung

`python -m unittest discover -s tests -v` und `python -m compileall -q custom_components`. Die Tests verwenden ausschließlich künstliche Kennungen und keine echte Hardware.
