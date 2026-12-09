import UIKit
import Capacitor

class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }

        if let storyboardWindow = window {
            if !(storyboardWindow.rootViewController is BizHubBridgeViewController) {
                storyboardWindow.rootViewController = BizHubBridgeViewController()
            }
            storyboardWindow.makeKeyAndVisible()
        } else {
            let createdWindow = UIWindow(windowScene: windowScene)
            createdWindow.rootViewController = BizHubBridgeViewController()
            createdWindow.makeKeyAndVisible()
            window = createdWindow
        }

        SceneDelegateProxy.shared.scene(scene, willConnectTo: session, options: connectionOptions)
        routeAppLinks(connectionOptions.urlContexts)
    }

    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        SceneDelegateProxy.shared.scene(scene, openURLContexts: URLContexts)
        routeAppLinks(URLContexts)
    }

    // 手机网页“在本机 App 中登录”拉起 App（自定义网址 bizhubbos://，登记在 Info.plist）：冷启动和已在后台两种都交给主页面。
    private func routeAppLinks(_ contexts: Set<UIOpenURLContext>) {
        guard let url = contexts.first(where: { $0.url.scheme?.lowercased() == "bizhubbos" })?.url,
              let controller = window?.rootViewController as? BizHubBridgeViewController else {
            return
        }
        controller.openAppLink(url)
    }

    func scene(_ scene: UIScene, continue userActivity: NSUserActivity) {
        SceneDelegateProxy.shared.scene(scene, continue: userActivity)
    }
}
