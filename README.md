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

## Prüfung

`python -m unittest discover -s tests -v` und `python -m compileall -q custom_components`. Die Tests verwenden ausschließlich künstliche Kennungen und keine echte Hardware.
