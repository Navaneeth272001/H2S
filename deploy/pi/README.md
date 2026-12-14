# Déploiement edge Pi — provisionnement et mise à jour signée

Canal pull signé : le Pi vérifie la signature cosign de chaque image avant de
l'installer, derrière NAT, sans aucun accès entrant. Une seule installation
manuelle, ensuite tout est autonome.

## Migration depuis le collecteur manuel

Le Pi du banc fait déjà tourner `main_collector.py` en processus direct
(venv, nohup ou service). Deux collecteurs simultanés signifient double
publication MQTT et double actionnement des relais : l'arrêt de l'ancien
est la première étape, pas une formalité.

1. Repérer le processus : `ps aux | grep main_collector` et
   `systemctl list-units | grep -i -E "h2s|collector"`.
2. S'il s'agit d'un service systemd : `sudo systemctl disable --now <nom>`.
   Sinon, tuer le processus.
3. Sauvegarder la configuration existante : le `.env` actuel du collecteur
   (emplacement selon l'installation, souvent à côté de `main_collector.py`)
   devient la base de `/etc/h2s-edge/collector.env`. Ne pas le recréer de
   zéro : il contient les vraies valeurs du site (MQTT, PostgreSQL, Jackery).
4. L'agent officiel (venv `/etc/h2s-agent`) ne bouge pas : ce n'est pas le
   même composant, il reste installé comme il est.

## Provisionnement initial (une fois, sur le Pi)

1. Installer Docker et le binaire cosign (arm64) :

   ```bash
   curl -fsSL https://get.docker.com | sh
   curl -L -o /usr/local/bin/cosign https://github.com/sigstore/cosign/releases/latest/download/cosign-linux-arm64
   chmod +x /usr/local/bin/cosign
   ```

2. Poser l'arborescence :

   ```bash
   sudo mkdir -p /etc/h2s-edge /opt/h2s-edge
   sudo cp docker-compose.pi.yml /etc/h2s-edge/
   sudo cp updater.sh /opt/h2s-edge/ && sudo chmod +x /opt/h2s-edge/updater.sh
   sudo cp h2s-updater.service h2s-updater.timer /etc/systemd/system/
   ```

3. Déposer les secrets et la conf (jamais dans le dépôt) :

   - `/etc/h2s-edge/cosign.pub` — clé publique de release (contrepartie de la clé CI)
   - `/etc/h2s-edge/registry-auth` — robot Harbor lecture seule, chmod 600 :
     `H2S_REGISTRY_USER=...` / `H2S_REGISTRY_PASSWORD=...`
   - `/etc/h2s-edge/collector.env` — conf du site, reprise du `.env` du
     collecteur manuel (voir migration), complétée de :
     - `BATTERY_SOC_OVERRIDE_ENABLED=false` **obligatoire hors banc d'essai (pilote / terrain)** : le flag `is_simulated` n'étant pas transmis dans le contrat strict à six clés envoyé au cloud, un SoC rejoué serait indiscernable d'une mesure réelle en base centrale
     - `SHELLY_DEVICES_JSON` généré depuis l'inventaire (référence banc : `H2S_Shelly_RPi/config/bench_devices.example.json`)
     - `SHELLY_EXECUTION_MODE=hardware` + `SHELLY_PHYSICAL_COMMANDS_ENABLED=true` le jour où la bascule réelle des relais est validée

4. Activer :

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now h2s-updater.timer
   ```

Le premier passage du timer résout le digest, vérifie la signature et installe. Logs : `journalctl -t h2s-updater`.

## Fonctionnement

- Le timer tire `updater.sh` toutes les 5 minutes.
- Le digest distant du tag suivi (`main-latest` par défaut) est comparé au digest épinglé localement.
- Toute nouvelle image est vérifiée par cosign avant installation : la signature porte sur le digest, un tag mutable ne peut pas servir de contenu non signé.
- Échec du healthcheck après bascule : retour automatique au digest précédent.
- Le healthcheck éprouve la boucle réelle du collecteur (heartbeat fichier), pas seulement le processus vivant.

## Différence assumée avec le plan initial

Le plan SCRUM-244 décrivait un manifeste de release signé coordonnant les deux
composants (agent + collecteur). La vague 1 déploie le collecteur seul sur le
banc : la paire tag + digest + signature cosign offre les mêmes garanties sans
la chorégraphie du manifeste. Le manifeste devient nécessaire quand l'image de
l'agent rejoint le canal — multi-composants à coordonner, multi-sites à versionner.

## Clé de release

Générée une fois hors dépôt : `cosign generate-key-pair`. La privée vit en
variable CI GitLab protégée et masquée (`COSIGN_PRIVATE_KEY_B64` en base64,
`COSIGN_PASSWORD`). La publique se dépose sur chaque Pi au provisionnement.
Rotation : nouvelle paire, redéposer la publique, mettre à jour la variable CI.
