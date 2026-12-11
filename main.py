import os
import cv2
import math
import time
import threading
from flask import Flask, Response, jsonify, render_template, request
from djitellopy import Tello
import webbrowser
from dotenv import load_dotenv
from services.marker import Marker

load_dotenv()

ip_address = os.getenv("IP_ADDRESS", "127.0.0.1")
port_ip_address = int(os.getenv("PORT_IP_ADDRESS", 5000))

Tello.FRAME_GRAB_TIMEOUT = 10
BATTERIA_MINIMA = 15

# Parametri dell'inseguimento: parti bassi e alza con cautela
MAX_AUTO_SPEED = 35  # limite di velocità in modalità auto (0-100)
KP_YAW = 60  # rotazione per centrare il marker in orizzontale
KP_UD = 50  # su/giù per centrare il marker in verticale
KP_FWD = 60  # avanti/indietro per mantenere la distanza
MARKER_1_TURN_ANGLE = 90  # gradi di rotazione verso destra al rilevamento del marker 1
MARKER_2_TURN_ANGLE = 90  # gradi di rotazione verso sinistra al rilevamento del marker 2
MARKER_3_FORWARD_DISTANCE = 100 # cm percorsi se rileva marker 3
MARKER_4_BACKWARD_DISTANCE = 100 # cm percorsi se rileva marker 4
MARKER_5_UP_DISTANCE = 100
MARKER_6_DOWN_DISTANCE = 100
MARKER_CONFIRM_FRAMES = 5  # frame consecutivi con il marker visibile prima di agire
MARKER_REARM_SECONDS = (
    1.5  # il marker deve sparire per questo tempo prima di poter agire di nuovo
)
FLIP_VIDEO = True  # specchia il video prima del rilevamento: lascialo True solo se il video è davvero specchiato

# Azioni dei marker: id -> (direzione, gradi, nome)
MARKER_ACTIONS = {
    1: ("cw", MARKER_1_TURN_ANGLE, "destra"),
    2: ("ccw", MARKER_2_TURN_ANGLE, "sinistra"),
    3: ("forward", MARKER_3_FORWARD_DISTANCE, "avanti"),
    4: ("backward", MARKER_4_BACKWARD_DISTANCE, "dietro"),
    5: ("up", MARKER_5_UP_DISTANCE, "in alto"),
    6: ("down", MARKER_6_DOWN_DISTANCE, "in basso")
}
DEADZONE = 0.08  # errori più piccoli di così vengono ignorati

app = Flask(__name__)
lock = threading.Lock()
tello = Tello()
frameReader = None
marker = Marker()

# Stato condiviso tra il thread di visione e le route Flask
state_lock = threading.Lock()
state = {
    "auto": False,
    "target_id": None,
    "area_target": None,
    "info": None,
    "command": [0, 0, 0, 0],
    "doing_action": False,  # rotazione in corso (comando bloccante, eseguito in un thread)
}
latest_jpeg = None

def clamp(valore):
    return max(-100, min(100, int(valore)))

def limit(valore):
    return max(-MAX_AUTO_SPEED, min(MAX_AUTO_SPEED, int(valore)))

def deadzone(errore):
    return 0 if abs(errore) < DEADZONE else errore

def compute_command(info, area_target):
    """Ritorna (leftRight, forwardBack, upDown, yaw) per centrare il marker."""

    yaw = limit(KP_YAW * deadzone(info["err_x"]))
    up_down = limit(
        -KP_UD * deadzone(info["err_y"])
    )  # y dell'immagine cresce verso il basso

    forward_back = 0
    if area_target:
        # il lato apparente del marker è proporzionale a 1/distanza, cioè alla radice dell'area
        err_dist = 1 - math.sqrt(info["area"] / area_target)
        forward_back = limit(KP_FWD * deadzone(err_dist))

    return (0, forward_back, up_down, yaw)

def stop_auto():
    """Disattiva la modalità auto e ferma il drone."""

    with state_lock:
        state["auto"] = False
        state["command"] = [0, 0, 0, 0]

        try:
            tello.send_rc_control(0, 0, 0, 0)
        except Exception as exc:
            print("Errore stop:", exc)

def fai_azione(tipo, valore):
    """Esegue l'azione marker. Il comando è bloccante, quindi gira in un thread a parte."""
    print("ESECUZIONE AZIONE:", tipo, valore)
    try:
        with lock:
            tello.send_rc_control(0, 0, 0, 0)
            time.sleep(0.2)
            if tipo == "cw":
                tello.rotate_clockwise(valore)
            elif tipo == "ccw":
                tello.rotate_counter_clockwise(valore)
            elif tipo == "forward":
                tello.move_forward(valore)
            elif tipo == "backward":
                tello.move_back(valore)
            elif tipo == "up":
                tello.move_up(valore)
            elif tipo == "down":
                tello.move_down(valore)
            elif tipo == "land":
                tello.land


    except Exception as exc:
        print("Errore azione:", exc)
    finally:
        with state_lock:
            state["doing_action"] = False

def openBrowser():
    time.sleep(5)
    webbrowser.open(f"http://{ip_address}:{port_ip_address}")

def vision_loop():
    """Legge i frame, rileva il marker e se auto è attivo, guida il drone."""

    global latest_jpeg

    # debounce delle azioni: un marker deve essere visto per più frame di fila
    seen_frames = {i: 0 for i in MARKER_ACTIONS}
    last_seen = {i: 0.0 for i in MARKER_ACTIONS}
    armed = {i: True for i in MARKER_ACTIONS}

    while True:
        try:
            if frameReader is None or frameReader.frame is None:
                time.sleep(0.1)
                continue

            frame = cv2.cvtColor(frameReader.frame, cv2.COLOR_RGB2BGR)

            if FLIP_VIDEO:
                frame = cv2.flip(frame, 1)

            with state_lock:
                target_id = state["target_id"]

            # i marker delle azioni non sono bersagli da inseguire
            frame, info = marker.detect(
                frame, target_id, exclude_ids=MARKER_ACTIONS.keys()
            )
            visti = marker.last_ids
            adesso = time.time()
            azione = None

            with state_lock:
                state["info"] = info
                auto = state["auto"]
                doing_action = state["doing_action"]

                for mid in MARKER_ACTIONS:
                    if mid in visti:
                        seen_frames[mid] += 1
                        last_seen[mid] = adesso
                    else:
                        seen_frames[mid] = 0

                        if adesso - last_seen[mid] > MARKER_REARM_SECONDS:
                            armed[mid] = True

                # le azioni dei marker agiscono solo in modalità auto
                if auto:
                    for mid in sorted(MARKER_ACTIONS):
                        if armed[mid] and seen_frames[mid] >= MARKER_CONFIRM_FRAMES:
                            azione = mid
                            break

                if azione is not None and tello.is_flying and not doing_action:
                    print("AZIONE ATTIVATA:", azione) #controllo
                    armed[azione] = False
                    doing_action = True
                    state["doing_action"] = True
                    tipo, valore, _ = MARKER_ACTIONS[azione]
                    threading.Thread(
                        target=fai_azione, args=(tipo, valore), daemon=True
                    ).start()

                # durante la rotazione niente comandi rc, per non sovrapporsi
                if auto and info and not doing_action:
                    command = compute_command(info, state["area_target"])
                else:
                    command = (0, 0, 0, 0)

                state["command"] = list(command)

                if auto and tello.is_flying and not doing_action:
                    tello.send_rc_control(*command)

            h, w = frame.shape[:2]
            cv2.drawMarker(
                frame, (w // 2, h // 2), (0, 255, 0), cv2.MARKER_CROSS, 24, 2
            )

            if auto:
                etichetta = "AUTO" if tello.is_flying else "AUTO (prova a terra)"
                cv2.putText(
                    frame,
                    etichetta,
                    (10, 30),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (0, 165, 255),
                    2,
                )

                if doing_action:
                    cv2.putText(
                        frame,
                        "Rotazione in corso...",
                        (10, 60),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.7,
                        (0, 165, 255),
                        2,
                    )
                elif azione is not None and not tello.is_flying:
                    nome = MARKER_ACTIONS[azione][2]
                    if azione == 1 or azione==2:
                        cv2.putText(
                            frame,
                            f"Marker {azione}: ruoterebbe a {nome}",
                            (10, 60),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.7,
                            (0, 165, 255),
                            2,
                        )
                    elif azione == 3:
                        cv2.putText(
                            frame,
                            f"Marker {azione}: andrebbe {nome}",
                            (10, 60),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.7,
                            (0, 165, 255),
                            2,
                        )

            ok, buf = cv2.imencode(".jpg", frame)

            if ok:
                latest_jpeg = buf.tobytes()

            time.sleep(1 / 15)
        except Exception as exc:
            print("Errore nel thread di visione: ", exc)
            time.sleep(0.5)

@app.route("/")
def index():
    return render_template("index.html")

@app.get("/status")
def status():
    with lock:
        try:
            batteria = tello.query_battery()
        except Exception:
            batteria = None

    return jsonify({"battery": batteria, "flying": tello.is_flying})

@app.get("/auto_state")
def auto_state():
    with state_lock:
        return jsonify(
            auto=state["auto"],
            target_id=state["target_id"],
            area_target=state["area_target"],
            info=state["info"],
            command=state["command"],
            flying=tello.is_flying,
        )

@app.post("/takeoff")
def takeoff():
    with lock:
        try:
            if tello.query_battery() < BATTERIA_MINIMA:
                return (
                    jsonify(ok=False, error="Batteria troppo scarica per decollare"),
                    400,
                )

            tello.takeoff()
        except Exception as exc:
            return jsonify(ok=False, error=str(exc)), 500

    return jsonify(ok=True)

@app.post("/land")
def land():
    stop_auto()

    with lock:
        try:
            tello.send_rc_control(0, 0, 0, 0)
            tello.land()
        except Exception as exc:
            return jsonify(ok=False, error=str(exc)), 500

    return jsonify(ok=True)

@app.post("/emergency")
def emergency():
    stop_auto()

    try:
        tello.emergency()
    except Exception as exc:
        return jsonify(ok=False, error=str(exc)), 500

    return jsonify(ok=True)

@app.post("/rc")
def rc():
    data = request.get_json(silent=True) or {}

    if state["auto"]:
        return jsonify(ok=True, ignored=True)

    if tello.is_flying:
        tello.send_rc_control(
            clamp(data.get("leftRight", 0)),
            clamp(data.get("forwardBack", 0)),
            clamp(data.get("upDown", 0)),
            clamp(data.get("yaw", 0)),
        )

    return jsonify(ok=True)

@app.post("/auto")
def set_auto():
    data = request.get_json(silent=True) or {}

    if data.get("enabled"):
        with state_lock:
            state["auto"] = True
    else:
        stop_auto()

    return jsonify(ok=True, auto=state["auto"])

@app.post("/target")
def set_target():
    data = request.get_json(silent=True) or {}
    value = data.get("id")

    try:
        target = None if value in (None, "") else int(value)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Id marker non valido"), 400

    if target is not None and not 0 <= target <= 249:
        return jsonify(ok=False, error="L'id deve essere tra 0 e 249"), 400

    with state_lock:
        state["target_id"] = target

    return jsonify(ok=True, id=target)

@app.post("/calibrate")
def calibrate():
    """Memorizza l'area attuale del marker come distanza obiettivo."""

    with state_lock:
        info = state["info"]

        if info is None:
            return jsonify(ok=False, error="Nessun marker visibile"), 400

        state["area_target"] = info["area"]

        return jsonify(ok=True, area_target=info["area"])

def generateFrames():
    while True:
        jpeg = latest_jpeg

        if jpeg is None:
            time.sleep(0.1)

            continue

        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"

        time.sleep(1 / 15)

@app.route("/video_feed")
def videoFeed():
    return Response(generateFrames(), mimetype="multipart/x-mixed-replace; boundary=frame")

if __name__ == "__main__":
    try:
        tello.connect(wait_for_state=False)
        time.sleep(3)

        tello.streamon()
        time.sleep(3)

        frameReader = tello.get_frame_read()
        print(f"Pannello su http://{ip_address}:{port_ip_address}")

        threading.Thread(target=vision_loop, daemon=True).start()
        threading.Thread(target=openBrowser, daemon=True).start()

        app.run(
            host=ip_address,
            port=port_ip_address,
            threaded=True,
            use_reloader=False
        )
    finally:
        try:
            if tello.is_flying:
                tello.send_rc_control(0, 0, 0, 0)
                tello.land()
        except Exception as exc:
            print("Errore atterraggio: ", exc)

        tello.end()
