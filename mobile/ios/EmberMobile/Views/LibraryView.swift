import SwiftUI

struct LibraryView: View {
    @EnvironmentObject private var model: AppModel
    @EnvironmentObject private var library: SharedLibraryModel

    var body: some View {
        NavigationStack {
            ZStack {
                EmberTheme.backgroundGradient.ignoresSafeArea()

                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 16) {
                        SharedLibrarySection()
                        Text("Search your local music library, then add songs to an Ember playlist. Playlists sync through your server and also work offline once downloaded.")
                            .font(.system(size: 12))
                            .foregroundStyle(EmberTheme.secondaryText)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .foregroundStyle(.white)
                    .padding(18)
                }
                .refreshable { await library.refresh() }
            }
            .navigationTitle("Library")
            .navigationBarTitleDisplayMode(.inline)
            .toolbarBackground(EmberTheme.background, for: .navigationBar)
            .toolbarBackground(.visible, for: .navigationBar)
            .toolbarColorScheme(.dark, for: .navigationBar)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        model.activeSheet = .settings
                    } label: {
                        Image(systemName: "gearshape.fill")
                            .foregroundStyle(EmberTheme.secondaryText)
                    }
                    .accessibilityLabel("Settings")
                }
            }
        }
    }
}
