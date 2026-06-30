#!/usr/bin/env python3
"""
Test simple pour vérifier si l'API Paradigm fonctionne
Teste l'endpoint de chat completion (le plus basique)
"""

import os
import sys
import httpx

PARADIGM_BASE_URL = "https://paradigm.lighton.ai"


def main() -> None:
    lighton_api_key = os.getenv("LIGHTON_API_KEY")
    if not lighton_api_key:
        print("❌ LIGHTON_API_KEY non définie")
        print("Exporter avec: export LIGHTON_API_KEY=sk-...")
        sys.exit(1)

    print(f"🔑 API Key trouvée: {lighton_api_key[:10]}...")
    print(f"🌐 Test de l'API: {PARADIGM_BASE_URL}")
    print()

    print("📝 Test 1: Chat Completion")
    print("-" * 50)

    try:
        with httpx.Client(timeout=30.0) as client:
            response = client.post(
                f"{PARADIGM_BASE_URL}/api/v2/chat/completions",
                headers={
                    "Authorization": f"Bearer {lighton_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "alfred-ft5",
                    "messages": [{"role": "user", "content": "Dis bonjour en une phrase"}],
                    "max_tokens": 50,
                },
            )

            print(f"Status: {response.status_code}")

            if response.status_code == 200:
                data = response.json()
                print("✅ Succès!")
                print(f"Réponse: {data['choices'][0]['message']['content'][:100]}")
            else:
                print(f"❌ Erreur HTTP {response.status_code}")
                print(f"Réponse: {response.text[:500]}")
                sys.exit(1)

    except httpx.TimeoutException:
        print("❌ Timeout: le serveur n'a pas répondu dans les délais")
        sys.exit(1)
    except httpx.TransportError as e:
        print(f"❌ Erreur réseau: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"❌ Exception inattendue: {e}")
        sys.exit(1)

    print()
    print("=" * 50)


if __name__ == "__main__":
    main()
