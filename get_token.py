import os
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]

def main():
    if not os.path.exists("client_secret.json"):
        print("Error: File client_secret.json tidak ditemukan di folder ini!")
        return

    flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", SCOPES)
    # access_type='offline' & prompt='consent' memastikan refresh_token selalu didapat
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    with open("token.json", "w") as token_file:
        token_file.write(creds.to_json())

    print("\nBERHASIL! File token.json telah dibuat.")
    print("Salin seluruh isi file token.json tersebut ke GitHub Secrets dengan nama: YT_TOKEN_JSON")

if __name__ == "__main__":
    main()
